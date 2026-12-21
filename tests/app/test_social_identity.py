"""Exercise social identity through Studio, with local transports and an offline decision spy."""

from uuid import uuid4

import httpx
import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginHealth, PluginMeta
from tuber_studio.core.social import Delivery, Inbound, Login, SocialAdapter, SocialProfile

SOCIAL = "/api/v1/operations/social"
SHARING = "/api/v1/persona/memory-sharing"
WORLD = "/api/v1/persona/world-state"
CAPS = ["direct", "group", "mentions"]
SECRET = "小黄花藏在蓝色纪念册里"
COMMAND = "核对鱼缸"


class LocalChannel(SocialAdapter):
    capabilities = CAPS

    def __init__(self, key, sent):
        self.meta = PluginMeta(id=key, name=key, domain="channel", capabilities=["social"])
        self.sent = sent

    def social_profile(self):
        return SocialProfile(
            id=self.meta.id,
            name=self.meta.name,
            platform=self.meta.id,
            description="测试渠道",
            capabilities=self.capabilities,
        )

    async def login(self, fields, session):
        return Login(
            state="connected", session={"local": True}, account_id="bot", capabilities=self.capabilities
        )

    async def send(self, session, message, before_send):
        before_send()
        self.sent.append(message)
        return Delivery(state="verified", receipt=message.id)


class Studio:
    def __init__(self, runtime, client):
        self.runtime = runtime
        self.client = client
        self.social = runtime.social
        self.sent = []
        self.inputs = []

    async def decide(self, payload):
        self.inputs.append(payload)
        return {"action": "reply", "text": "我来核对一下"}

    async def get(self, path=SOCIAL):
        return (await self.client.get(path)).raise_for_status().json()

    async def policy(self, *, commands=False, status=200):
        data = await self.get()
        for key, access in data["policy"]["channels"].items():
            access.update(capabilities=CAPS, owner_commands=commands and key == "alpha")
        response = await self.client.put(
            SOCIAL + "/policy",
            json={
                "revision": data["revision"],
                "policy": data["policy"],
            },
        )
        assert response.status_code == status, response.text

    def receive(self, text, sender="person", *, key="alpha", group=False, **kwargs):
        event = Inbound(
            id=uuid4().hex,
            sender=sender,
            name="号主",
            text=text,
            scope="group" if group else "direct",
            peer="room" if group else sender,
            mentioned=group,
            **kwargs,
        )
        self.social.ingest(a=self.social.connected(key), events=[event])
        thread = next(
            t
            for t in self.social.overview().conversations
            if t.channel == key and t.peer == event.peer and t.scope == event.scope
        )
        return thread.id, self.social.thread(thread.id).messages[-1]

    async def challenge(self, thread):
        result = await self.client.post(f"{SOCIAL}/conversations/{thread}/challenge")
        return result.raise_for_status().json()["code"]

    async def bind(self):
        thread, _ = self.receive("你好")
        _, message = self.receive(await self.challenge(thread))
        assert message.state == "command"
        return thread

    async def share(self, grants):
        options = await self.get(SHARING)
        result = await self.client.put(SHARING, json={"revision": options["revision"], "grants": grants})
        assert result.raise_for_status().json()["grants"] == grants

    def grant(self):
        item = self.runtime.unified_memory.add_memory(SECRET, character_id=self.runtime.character["id"])
        return {"platform": "alpha", "uid": "person", "memory_id": item["id"]}

    async def draft(self, **kwargs):
        thread, source = self.receive("记得吗？", **kwargs)
        path = f"{SOCIAL}/conversations/{thread}"
        (await self.client.post(path + "/draft", json={"message_id": source.id})).raise_for_status()
        draft = (await self.get(path))["messages"][-1]
        assert draft["state"] == "draft" and draft["reply_to"] == source.id
        return {
            "request_id": uuid4().hex,
            "draft_id": draft["id"],
            "reply_to": source.id,
            "text": draft["text"],
        }


@pytest.fixture
async def studio(settings, monkeypatch):
    channel = Channel()
    app = create_app(settings, adapter=channel)
    runtime = app.state.runtime
    await runtime.open()
    try:
        bind_studio(app.state, channel, monkeypatch)
        await runtime.social.close()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://studio.example"
        ) as client:
            assert (await client.get(SOCIAL)).status_code == 401
            client.headers["Authorization"] = "Bearer " + settings.admin_token
            local = Studio(runtime, client)
            monkeypatch.setattr(runtime.social, "decide", local.decide)
            for key in ("alpha", "beta"):
                runtime.plugins.get_registry("channel").register(LocalChannel(key, local.sent))
                (await client.post(f"{SOCIAL}/channels/{key}/login", json={})).raise_for_status()
            await local.policy()
            yield local
            assert not channel.sent
    finally:
        await app.state.browsing.close()
        await runtime.close()
        await channel.close()
        runtime.store.close()


async def test_gallery_send_api_rechecks_account_and_returns_receipt_preview(studio, monkeypatch):
    channel = studio.social.registry.get("alpha")
    monkeypatch.setattr(channel, "image_mimes", ("image/gif",))
    monkeypatch.setattr(channel, "capabilities", [*CAPS, "gif_direct"])
    await studio.social.logout("alpha")
    await studio.social.login("alpha", {})
    data = await studio.get()
    data["policy"]["channels"]["alpha"]["capabilities"] = channel.capabilities
    (
        await studio.client.put(
            SOCIAL + "/policy",
            json={
                "policy": data["policy"],
                "revision": data["revision"],
            },
        )
    ).raise_for_status()
    runtime = studio.runtime
    content = (runtime.settings.root / "assets/whale/cheerful.gif").read_bytes()
    item = await runtime.pets.catalog.register(
        runtime.character,
        content,
        title="开心",
        emotions=["cheerful"],
        source={"kind": "user_upload", "author": "fixture"},
        license={"name": "fixture"},
    )
    key, source = studio.receive("开心")
    path = f"{SOCIAL}/conversations/{key}"
    media = (await studio.get(path))["media"]
    assert media["standalone"] and not media["bundled"] and media["mimes"] == ["image/gif"]
    assert any(candidate["meme_id"] == item["asset_id"] for candidate in media["candidates"])
    req = {"request_id": "img", "reply_to": source.id}
    assert (await studio.client.post(path + "/send", json=req)).status_code == 422
    req["meme_id"] = item["asset_id"]
    assert (await studio.client.post(path + "/send", json={**req, "text": "一起发"})).status_code == 409
    (await studio.client.post(path + "/send", json=req)).raise_for_status()
    out = (await studio.get(path))["messages"][-1]
    assert out["state"] == "verified" and out["text"] == "" and out["meme_id"] == item["asset_id"]
    assert (await studio.client.get(out["meme_url"])).content == content
    (packet,) = studio.sent
    assert packet.image.content == content


async def test_proof_and_shared_memory_are_bound_to_one_direct_endpoint(studio):
    thread, _ = studio.receive("你好")
    await studio.policy(commands=True, status=409)
    code = await studio.challenge(thread)
    for attempt in (
        {"group": True},
        {"forwarded": True},
        {"quote": "old"},
        {"sender": "other"},
        {"key": "beta"},
    ):
        key, message = studio.receive(code, **attempt)
        assert message.state == "blocked" and not message.text
        assert code not in str(await studio.get(f"{SOCIAL}/conversations/{key}"))
        assert not any(t["owner"] for t in (await studio.get())["conversations"])
    assert studio.receive(code)[1].state == "command"
    assert studio.receive(code)[1].state == "blocked"
    assert [t["id"] for t in (await studio.get())["conversations"] if t["owner"]] == [thread]
    grant = studio.grant()
    await studio.draft()
    assert SECRET not in str(studio.inputs[-1])
    await studio.share([grant])
    await studio.draft()
    assert SECRET in studio.inputs[-1]["shared_memory"]
    assert SECRET not in str(await studio.get(f"{SOCIAL}/conversations/{thread}"))
    for target in (
        {"group": True},
        {"sender": "other"},
        {"key": "beta"},
        {"quote": "old"},
        {"forwarded": True},
    ):
        await studio.draft(**target)
        assert not studio.inputs[-1].get("shared_memory") and SECRET not in str(studio.inputs[-1])
    assert not studio.sent


@pytest.mark.parametrize("change", ["revoke", "regrant", "unbind"])
async def test_private_draft_rechecks_its_original_authority(studio, change):
    thread = await studio.bind()
    grant = studio.grant()
    await studio.share([grant])
    body = await studio.draft()
    assert SECRET in studio.inputs[-1]["shared_memory"]
    if change == "unbind":
        (await studio.client.delete(SOCIAL + "/channels/alpha/owner")).raise_for_status()
        assert not (await studio.get(SHARING))["grants"]
        await studio.bind()
        assert not (await studio.get(SHARING))["grants"]
    else:
        await studio.share([])
        if change == "regrant":
            await studio.share([grant])
    send = f"{SOCIAL}/conversations/{thread}/send"
    assert (await studio.client.post(send, json=body)).status_code == 409
    assert not studio.sent
    fresh = await studio.draft()
    assert (SECRET in str(studio.inputs[-1])) == (change == "regrant")
    (await studio.client.post(send, json=fresh)).raise_for_status()
    assert [message.peer for message in studio.sent] == ["person"]


async def test_verified_reply_does_not_restore_revoked_private_context(studio, monkeypatch):
    thread = await studio.bind()
    await studio.share([studio.grant()])

    async def recall(payload):
        assert SECRET in payload["shared_memory"]
        return {"action": "reply", "text": SECRET}

    with monkeypatch.context() as patch:
        patch.setattr(studio.social, "decide", recall)
        body = await studio.draft()
    path = f"{SOCIAL}/conversations/{thread}"
    (await studio.client.post(path + "/send", json=body)).raise_for_status()
    assert studio.sent[0].text == SECRET
    await studio.share([])
    assert (await studio.get(path))["messages"][-1]["state"] == "verified"
    await studio.draft()
    assert SECRET not in str(studio.inputs[-1])


async def test_linked_contacts_share_relationship_projection_without_private_grants(studio):
    owner = await studio.bind()
    grant = studio.grant()
    await studio.share([grant])
    threads = {"alpha": studio.receive("你好", "friend")[0], "beta": studio.receive("你好", key="beta")[0]}

    async def sessions():
        people = (await studio.get(WORLD))["people"]
        others = [p for p in people if (p["platform"], p["uid"]) in {("alpha", "friend"), ("beta", "person")}]
        assert len(others) == 2 and not any(p["owner"] for p in others)
        for person in others:
            t, account = studio.social.conversation(threads[person["platform"]])
            view = studio.social.actor_view(t, account, person["uid"])
            assert view["tier"] == "STRANGER" and view["stage"] == person["stage"]
        return {p["platform"]: p["verified_sessions"] for p in others}

    assert await sessions() == {"alpha": 1, "beta": 1}
    first, second = (f"{SOCIAL}/conversations/{key}" for key in threads.values())
    assert (await studio.client.post(second + "/link", json={"other_id": owner})).status_code == 409
    (await studio.client.post(first + "/link", json={"other_id": threads["beta"]})).raise_for_status()
    assert await sessions() == {"alpha": 2, "beta": 2}
    options = await studio.get(SHARING)
    assert options["grants"] == [grant]
    drafts = {}
    for platform, uid in (("alpha", "friend"), ("beta", "person")):
        assert {"platform": platform, "uid": uid} not in options["recipients"]
        invalid = grant | {"platform": platform, "uid": uid}
        result = await studio.client.put(SHARING, json={"revision": options["revision"], "grants": [invalid]})
        assert result.status_code == 409
        drafts[platform] = await studio.draft(key=platform, sender=uid)
        assert not studio.inputs[-1]["sender"]["owner"] and SECRET not in str(studio.inputs[-1])
    assert (await studio.client.post(second + "/challenge")).status_code == 409
    (await studio.client.delete(second + "/link")).raise_for_status()
    assert await sessions() == {"alpha": 1, "beta": 1}
    for platform, path in (("alpha", first), ("beta", second)):
        assert not (await studio.get(path))["conversation"]["person_id"]
        assert (await studio.client.post(path + "/send", json=drafts[platform])).status_code == 409
    assert not studio.sent


class OwnerSkill:
    meta = PluginMeta(id="tank_check", domain="skill", name="核对鱼缸", capabilities=["owner_command"])

    def __init__(self):
        self.turns = []

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="skill", enabled=True, status="ready")

    def match_owner_command(self, text):
        return text if text == COMMAND else None

    async def handle_owner_command(self, turn, selection, model):
        turn.verify()
        self.turns.append(turn)
        return {"reply_text": "鱼缸已核对"}

    def current_receipt(self, reference):
        return None


@pytest.mark.parametrize("change", ["role", "logout"])
async def test_command_requires_current_verified_direct_instruction(studio, change):
    skill = OwnerSkill()
    studio.runtime.plugins.get_registry("skill").register(skill)
    thread = await studio.bind()
    _, disabled = studio.receive(COMMAND)
    await studio.social.process(disabled.id)
    await studio.policy(commands=True)
    for attempt in (
        {"group": True},
        {"sender": "other"},
        {"key": "beta"},
        {"forwarded": True},
        {"quote": "old"},
        {"at": 1},
    ):
        _, message = studio.receive(COMMAND, **attempt)
        await studio.social.process(message.id)
    assert not skill.turns and not studio.sent
    _, command = studio.receive(COMMAND)
    await studio.social.process(command.id)
    await studio.social.process(command.id)
    assert [turn.instruction for turn in skill.turns] == [COMMAND]
    turn = skill.turns[0]
    assert turn.conversation == "social:" + thread
    assert [(m.scope, m.peer, m.text) for m in studio.sent] == [("direct", "person", "鱼缸已核对")]
    assert studio.sent[0].reply_to == studio.social.message(command.id)["wire_id"]
    _, queued = studio.receive(COMMAND)
    if change == "role":
        runtime = studio.runtime
        previous = runtime.character["id"]
        runtime.store.save_character(runtime.character | {"id": "another-role"})
        runtime.store.activate("another-role")
        assert not (await studio.get())["conversations"]
        runtime.store.activate(previous)
    else:
        (await studio.client.post(SOCIAL + "/channels/alpha/logout")).raise_for_status()
        (await studio.client.post(SOCIAL + "/channels/alpha/login", json={})).raise_for_status()
        await studio.policy()
    with pytest.raises(ValueError):
        turn.verify()
    assert not any(t["owner"] for t in (await studio.get())["conversations"])
    assert queued.id not in [m["id"] for m in studio.social.pending()]
    assert len(skill.turns) == len(studio.sent) == 1


async def test_contacts_own_private_words_are_granted_per_source_and_rechecked_on_send(studio):
    first, source = studio.receive(SECRET, sender="friend")
    other, _ = studio.receive("你好", sender="same", key="beta")
    root = f"{SOCIAL}/conversations/"
    (await studio.client.post(root + first + "/link", json={"other_id": other})).raise_for_status()
    await studio.draft(key="beta", sender="same")
    assert "shared_memory" not in studio.inputs[-1]

    async def toggle(enabled):
        row = (await studio.get(root + first))["messages"][0]
        assert row["shareable"] and row["shared"] != enabled and row["share_targets"] == ["beta · same"]
        body = {"revision": row["sharing_revision"], "enabled": enabled}
        response = await studio.client.put(f"{SOCIAL}/messages/{source.id}/sharing", json=body)
        response.raise_for_status()
        assert (
            await studio.client.put(f"{SOCIAL}/messages/{source.id}/sharing", json=body)
        ).status_code == 409

    await toggle(True)
    draft = await studio.draft(key="beta", sender="same")
    assert studio.inputs[-1]["shared_memory"] == [SECRET]
    for change in ({"group": True}, {"forwarded": True}, {"sender": "someone"}):
        await studio.draft(**({"key": "beta", "sender": "same"} | change))
        assert SECRET not in str(studio.inputs[-1])
    await toggle(False)
    await toggle(True)
    assert (await studio.client.post(root + other + "/send", json=draft)).status_code == 409
    assert not studio.sent
    (await studio.client.delete(root + first + "/link")).raise_for_status()
    assert not (await studio.get(root + first))["messages"][0]["shared"]


async def test_owner_authorization_overrides_and_unified_approval_http_endpoints(studio):
    thread = await studio.bind()
    data = await studio.get()
    data["policy"]["preferred_contact_channel"] = "alpha"
    data["policy"]["studio_incoming_calls"] = True
    data["policy"]["channels"]["alpha"].update(
        capabilities=CAPS,
        owner_commands=True,
        approval_confirmations=True,
        incoming_calls=True,
    )
    updated = (
        await studio.client.put(SOCIAL + "/policy", json={"revision": data["revision"], "policy": data["policy"]})
    ).raise_for_status().json()
    assert updated["policy"]["preferred_contact_channel"] == "alpha"
    assert updated["policy"]["studio_incoming_calls"] is True

    # Query owner authorization endpoint (for C & F)
    auth = (await studio.client.get(SOCIAL + "/owner-authorization")).raise_for_status().json()
    assert auth["preferred_contact_channel"] == "alpha"
    assert auth["studio_incoming_calls"] is True
    alpha_grant = next(ch for ch in auth["channels"] if ch["channel"] == "alpha")
    assert alpha_grant["thread_id"] == thread
    assert alpha_grant["permissions"]["delegation"] is True
    assert alpha_grant["permissions"]["high_risk_confirmation"] is True
    assert alpha_grant["permissions"]["incoming_calls"] is True
    assert alpha_grant["permissions"]["media"] is False

    # Add & revoke temporary override via HTTP API and verify ControlService overrides endpoint syncs
    with_ov = (
        await studio.client.post(
            SOCIAL + "/overrides",
            json={"channel": "alpha", "overrides": {"approval_confirmations": False}, "duration_minutes": 30, "reason": "暂停确认"},
        )
    ).raise_for_status().json()
    assert len(with_ov["overrides"]) == 1
    assert with_ov["effective_policy"]["channels"]["alpha"]["approval_confirmations"] is False
    ctrl_ov = (await studio.client.get("/api/v1/control/overrides", params={"domain": "system"})).raise_for_status().json()
    assert ctrl_ov["overrides"]["system"]["active"] is True

    # Clear via ControlService endpoint -> social overview immediately reflects clean state
    (await studio.client.delete("/api/v1/control/overrides/system")).raise_for_status()
    after_clear = await studio.get()
    assert after_clear["overrides"] == []
    assert after_clear["effective_policy"]["channels"]["alpha"]["approval_confirmations"] is True

    # Stage T1 preview via Control API -> inspect via /api/v1/control/approvals -> dispatch & confirm via reply code!
    req_id = str(uuid4())
    staged = (
        await studio.client.post(
            f"/api/v1/control/previews/{req_id}",
            json={"scope": "session", "ops": [{"domain": "operations", "target": "automation.start", "value": True}]},
        )
    ).raise_for_status().json()
    assert staged["preview_version"] and staged["expires_at"]
    approvals = (await studio.client.get("/api/v1/control/approvals")).raise_for_status().json()["approvals"]
    assert any(item["request_id"] == req_id and item["status"] == "pending" for item in approvals)

    # Grant proactive_direct so we can dispatch confirmation code to alpha
    alpha_plugin = studio.social.registry.get("alpha")
    alpha_plugin.capabilities = [*CAPS, "proactive_direct"]
    await studio.social.logout("alpha")
    await studio.social.login("alpha", {})
    await studio.policy()
    thread = await studio.bind()
    cur = await studio.get()
    cur["policy"]["channels"]["alpha"].update(
        capabilities=[*CAPS, "proactive_direct"],
        approval_confirmations=True,
    )
    (await studio.client.put(SOCIAL + "/policy", json={"revision": cur["revision"], "policy": cur["policy"]})).raise_for_status()

    dispatch = (
        await studio.client.post(f"{SOCIAL}/approvals/{req_id}/dispatch", json={"channel": "alpha", "ttl_seconds": 300})
    ).raise_for_status().json()
    assert dispatch["delivery_method"] == "reply_code" and dispatch["state"] == "pending"
    import re
    code = re.search(r"CONFIRM-[A-F0-9]+", studio.sent[-1].text).group(0)
    _, reply_msg = studio.receive(code)
    await studio.social.process(reply_msg.id)
    detail = (await studio.client.get(f"/api/v1/control/approvals/{req_id}")).raise_for_status().json()
    assert detail["status"] == "applied"
    assert detail["resolved_by"]["channel"] == "alpha"
    assert detail["external_dispatches"][0]["state"] == "consumed"

