"""Private reply grant lifecycle with a real Studio, offline model and local-only inbox."""

import json
import time

import pytest

from tests.support.fake_bilibili import DMDelivery
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.app import create_app
from tuber_studio.core.store import editable_character
from tuber_studio.persona.memory.daily.models import MemoryChanged
from tuber_studio.persona.memory.sharing import SharingGrant, SharingRequest, linked_actors


@pytest.fixture
async def studio(settings, monkeypatch):
    channel, delivery = Channel(), DMDelivery()
    state = create_app(settings, adapter=channel, message_adapter=delivery).state
    await state.runtime.open()
    bind_studio(state, channel, monkeypatch)
    await state.messages.configure({"enabled": True})
    try:
        yield state
    finally:
        await state.messages.close()
        await state.browsing.close()
        await state.runtime.close()
        await channel.close()
        state.store.close()


def event(uid="20"):
    return {
        "account_id": "100", "platform": "bilibili", "platform_user_id": uid,
        "recipient": {"uid": uid}, "delivery_channel": "private_message", "contact_type": "reply",
    }


def grant(runtime):
    card = runtime.character
    sharing = runtime.private_sharing
    saved = runtime.unified_memory.add_memory("蓝色纪念册放在书房", character_id=card["id"])
    options = sharing.options(card, "100")
    assert options.enabled and [peer.uid for peer in options.recipients] == ["20", "21"]
    assert saved["id"] in [item.id for item in options.memories]
    item = SharingGrant(platform="bilibili", uid="20", memory_id=saved["id"])
    return sharing.replace(card, "100", SharingRequest(revision=options.revision, grants=[item]))


async def test_verified_private_reply_only_and_stale_replacement(studio, monkeypatch):
    runtime = studio.runtime
    sharing, card = runtime.private_sharing, runtime.character
    principal, registry = runtime.daily_memory.private_owner, runtime.plugins.get_registry("channel")
    assert linked_actors(card, "studio", principal, principal, registry) == (("bilibili", "20"), ("bilibili", "21"))
    assert not linked_actors(card, "other", "20", principal, registry)
    assert not linked_actors(card, "bilibili", "500", principal, registry)
    assert not sharing.project_message(card, event())
    assert not sharing.options(card, "").enabled
    options = grant(runtime)
    current, audit = sharing.project_message(card, event())
    assert "蓝色纪念册" in current
    assert "蓝色纪念册" not in str(audit)
    with monkeypatch.context() as guard:
        guard.setattr(runtime.unified_memory, "for_prompt", lambda *_a, **_kw: pytest.fail("读取了无权访问的记忆"))
        for other in [
            event("21"), event("500"), event() | {"recipient": {"uid": "21"}},
            event() | {"account_id": "101"}, event() | {"platform": "other"},
            event() | {"contact_type": "outreach"}, event() | {"delivery_channel": "public"},
        ]:
            assert not sharing.project_message(card, other)
    with pytest.raises(ValueError):
        sharing.replace(card, "101", SharingRequest(revision=options.revision, grants=[]))
    with pytest.raises(ValueError):
        stranger = options.grants[0].model_copy(update={"uid": "500"})
        sharing.replace(card, "100", SharingRequest(revision=options.revision, grants=[stranger]))
    revoked = sharing.replace(card, "100", SharingRequest(revision=options.revision, grants=[]))
    with pytest.raises(ValueError):
        sharing.replace(card, "100", SharingRequest(revision=options.revision, grants=options.grants))
    sharing.replace(card, "100", SharingRequest(revision=revoked.revision, grants=options.grants))
    with pytest.raises(MemoryChanged):
        sharing.validate(audit, card)
    registry.set_enabled("bilibili_dm", False)
    assert not sharing.project_message(card, event())
    assert not linked_actors(card, "bilibili", "20", principal, registry)


async def test_private_channel_failure_degrades_only_that_channel(studio, monkeypatch):
    runtime = studio.runtime
    grant(runtime)
    registry = runtime.plugins.get_registry("channel")
    channel = registry.get("bilibili_dm")

    def fail(_card):
        raise RuntimeError("secret")

    monkeypatch.setattr(channel, "bound_owner_uids", fail)
    assert not runtime.private_sharing.project_message(runtime.character, event())
    health = {item.plugin_id: item for item in registry.list_health()}
    assert health["bilibili_dm"].status == "degraded" and "secret" not in str(health["bilibili_dm"])
    assert health["bilibili_comment"].status == "ready"


@pytest.mark.parametrize("change", ["source", "preference", "opt_out", "unbind", "account"])
async def test_changed_dependencies_never_resurrect_a_grant(studio, change):
    runtime, store = studio.runtime, studio.store
    sharing, card = runtime.private_sharing, runtime.character
    options = grant(runtime)
    _, audit = sharing.project_message(card, event())
    memory_id = options.grants[0].memory_id
    if change == "source":
        runtime.unified_memory.update_memory(memory_id, content="改放在窗台")
        runtime.unified_memory.update_memory(memory_id, content="蓝色纪念册放在书房")
    elif change == "preference":
        for enabled in (False, True):
            runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), enabled)
    elif change == "opt_out":
        for enabled in (False, True):
            runtime.relationships.apply_audience_opt_out(
                "100", card["id"], "bilibili", "20", enabled=enabled, source_id="test", quote="test",
            )
    elif change == "unbind":
        store.replace_character(editable_character(card) | {"bilibili_owner": None})
        store.replace_character(editable_character(card))
    elif change == "account":
        for uid in ("101", "100"):
            store.set("browsing_discovery_account", {"account_id": uid})
    with pytest.raises(MemoryChanged):
        sharing.validate(audit, runtime.character)
    assert not sharing.project_message(runtime.character, event())
    assert not sharing.options(runtime.character, "100").grants
    assert runtime.unified_memory.get(memory_id)["content"] == "蓝色纪念册放在书房"


@pytest.mark.parametrize("withdraw", ["before_review", "before_write", "after_delivery"])
async def test_inbox_to_review_to_submit_and_revoke(studio, monkeypatch, withdraw):
    runtime, service = studio.runtime, studio.messages
    runtime.unified_memory.add_memory("未选中的白色纪念册", character_id=runtime.character["id"])
    options = grant(runtime)
    packets = []
    original = runtime.operation_llm.generate

    async def capture(messages, *args, **kwargs):
        packets.append(str(messages))
        return await original(messages, *args, **kwargs)

    monkeypatch.setattr(runtime.operation_llm, "generate", capture)
    source, _ = service.ingest({
        "account_id": "100", "message_id": "message-1", "platform_user_id": "20", "display_name": "号主",
        "text": "我说过的纪念册还在吗？", "timestamp": time.time(),
    })
    identity = service.enqueue("message", source, schedule=False)
    await service._generate_owned(identity, False)
    row = studio.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert row["status"] == "pending_review", row.get("error")
    assert "蓝色纪念册" in packets[-1] and "白色纪念册" not in packets[-1]
    check = json.loads(row["answer_check"])
    assert check["private_sharing"]["uid"] == "20"
    assert "蓝色纪念册" not in row["answer_check"]
    assert not row.get("image_ref")
    with pytest.raises(ValueError, match="文字"):
        service.review(identity, "reselect_image")

    def revoke():
        runtime.private_sharing.replace(runtime.character, "100", SharingRequest(revision=options.revision, grants=[]))

    if withdraw == "before_review":
        revoke()
        with pytest.raises(MemoryChanged):
            service.review(identity, "approve")
    else:
        service.review(identity, "approve")
        if withdraw == "after_delivery":
            assert (await service.send(identity))["status"] == "published"
            revoke()
            assert len(service.adapter.sent) == 1
            view = service._draft_view(studio.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,)))
            assert view["status"] == "published" and view["receipt"]
            return

        send = service.adapter.send

        async def intercept(*args, **kwargs):
            revoke()
            return await send(*args, **kwargs)

        monkeypatch.setattr(service.adapter, "send", intercept)
        with pytest.raises(MemoryChanged):
            await service.send(identity)
    with pytest.raises(MemoryChanged):
        service.review(identity, "copy")
    view = service._draft_view(studio.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,)))
    assert view["status"] == "failed" and not view["text"]
    assert not service.adapter.sent
    assert studio.store.one("SELECT content FROM dm_inbox WHERE id=?", (source,))["content"] == "我说过的纪念册还在吗？"
