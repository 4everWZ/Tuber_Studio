"""Actual scoped owner chat/live action routes using the existing calendar and presence registry."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tests.support.agent_helpers import studio as studio
from tuber_studio.core.models import Event
from tuber_studio.persona.context import situation


class Overlay:
    def __init__(self):
        self.frames = []

    async def send_json(self, message):
        self.frames.append(message)


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not (result := predicate()):
            await asyncio.sleep(0.01)
        return result


def freeze_situation(monkeypatch):
    current = [datetime(2031, 12, 25, 4, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)

    monkeypatch.setattr(situation, "datetime", Clock)
    return current


@pytest.mark.asyncio
async def test_shared_situation_native_chat_live_and_reversible_stage(studio, monkeypatch):
    runtime, client = studio
    day = freeze_situation(monkeypatch)
    gathered = {}

    async def owner_model(messages, schema, **kwargs):
        if schema["title"] == "TurnRoute":
            return {"route": "chat", "action": "chat"}
        if schema["title"] == "FrontDialogueReply":
            gathered["owner"] = json.dumps(messages, ensure_ascii=False)
            return {"reply_markdown": "今天可以自由安排自己的节目。"}
        raise AssertionError(schema["title"])

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", owner_model, raising=False)
    response = await client.post("/api/v1/agent/chat", json={"request_id": str(uuid4()), "message": "今天想做什么？"})
    assert response.status_code == 200, response.text
    assert "christmas:2031" in gathered["owner"] and "圣诞节" in gathered["owner"]
    assert "current_viewer" not in gathered["owner"]
    shared = situation.read_situation(runtime.plugins, runtime.live.timezone())
    occasion, = shared["calendar_opportunities"]
    # Dynamic's native source entry consumes the same registry/date identity. It may freely decline publication.
    from tuber_studio.operations.channels.dynamics.materials import MaterialFilter
    from tuber_studio.operations.channels.dynamics.observation_sources import calendar_sources
    source, = calendar_sources(runtime.browsing.dynamics, (), MaterialFilter(), now=day[0])
    assert source["calendar"] == occasion and not source["fictional"]

    await runtime.control("start")
    overlay = Overlay()
    await runtime.live.attach_overlay(overlay)
    assert runtime.live.project_world_state()["situation"] == shared
    assert runtime.live.voice_bridge.build_context_payload()["world_state"]["situation"] == shared
    base = runtime.live.media.base_scene()
    endpoint = "/api/v1/live/plugins/situational_stage/action"
    body = {"action": "decorate", "request_id": str(uuid4()), "params": {
        "opportunity_id": occasion["id"], "date": occasion["date"], "text": "节日快乐 ✧",
    }}
    response = await client.post(endpoint, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["active"] and result["changed"] and result["overlay_accepted"]
    item = result["scene_item"]
    assert item["kind"] == "decoration" and item["text"] == "节日快乐 ✧"
    assert item in runtime.live.media.scene()["items"]
    assert item in next(frame["scene"]["items"] for frame in reversed(overlay.frames) if frame.get("scene"))
    assert runtime.live.media.base_scene() == base
    again = await client.post(endpoint, json=body | {"request_id": str(uuid4())})
    assert again.status_code == 200 and not again.json()["changed"] and "_receipt_id" not in again.json()
    # Cross date: no calendar opportunities, no decor action advertised, stale requests fail.
    day[0] = datetime(2031, 12, 26, 4, tzinfo=UTC)
    await runtime.live.plugin_registry.tick_plugins(runtime.live)
    assert runtime.live.media.situational_decoration() is None
    assert runtime.live.media.scene() == base
    assert not any(a["plugin_id"] == "situational_stage" for a in runtime.live.plugin_registry.available_plugin_actions(runtime.live))
    stale = await client.post(endpoint, json=body | {"request_id": str(uuid4())})
    assert stale.status_code >= 400
    assert runtime.live.project_world_state()["situation"]["calendar_opportunities"] == []
    ordinary = await client.post("/api/v1/agent/chat", json={"request_id": str(uuid4()), "message": "今天想做什么？"})
    assert ordinary.status_code == 200, ordinary.text
    assert "christmas:2031" not in gathered["owner"]
    # Second actual calendar opportunity, using the same action unchanged; no specialized holiday branch.
    day[0] = datetime(2028, 12, 21, 4, tzinfo=UTC)
    other, = situation.read_situation(runtime.plugins, runtime.live.timezone())["calendar_opportunities"]
    assert other["id"].startswith("winter_solstice:")
    body["request_id"] = str(uuid4())
    body["params"] = {"opportunity_id": other["id"], "date": other["date"], "text": "今天是冬至 ✧"}
    second = await client.post(endpoint, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["scene_item"]["text"] == "今天是冬至 ✧"
    await runtime.control("stop")
    assert runtime.live.media.scene() == base
    assert runtime.live.media.situational_decoration() is None


async def test_verified_entry_first_chat_and_queued_calendar_replay(runtime, monkeypatch):
    day = freeze_situation(monkeypatch)
    frames = {}
    char = runtime.character
    account = "fixture-account"
    for uid in ("known-entry", "known-chat", "queued-known"):
        # Stored verified past public experiences for these exact IDs, not aliases.
        runtime.relationships.record_live_experience(
            "previous-session", char["id"], "mock", uid, "fixture-receipt-" + uid,
            "shared_game", "共同完成过一次公开节目", account_id=account, memory_enabled=True,
        )

    async def capture(messages, schema, **kwargs):
        for message in messages:
            content = message["content"]
            if isinstance(content, str) and content.startswith("直播间状态快照："):
                snapshot = json.loads(content.split("：", 1)[1])["world_state"]
            if isinstance(content, str) and content.startswith("当前观众消息："):
                event = json.loads(content.split("：", 1)[1])
                frames[event["event_id"]] = snapshot
        return {"skip": True, "reason": "离线回放仅验证实际状态，不触发声音"}

    monkeypatch.setattr(runtime.llm, "generate_live_json", capture, raising=False)
    await runtime.control("start")
    overlay = Overlay()
    await runtime.live.attach_overlay(overlay)

    def entry(event_id, uid):
        return Event(event_id=event_id, platform="mock", room_id="r1", platform_user_id=uid,
                     display_name="相同昵称", type="activity", metadata={"entry": {"trusted": True,
                        "source": "mock_entry", "session_id": runtime.live.session_id, "allow_welcome": True}})

    async def submit(event, expect_queued=True):
        result = await runtime.live.submit(event, verified_account_id=account)
        if expect_queued:
            assert result["status"] == "queued", result
            await wait_for(lambda: frames.get(event.event_id))
            await wait_for(lambda: not runtime.live.busy)
            return frames[event.event_id]
        return result

    first = await submit(entry("verified-1", "known-entry"))
    viewer = first["current_viewer"]
    assert viewer["known_viewer"] and viewer["greeting_opportunity"] == "verified_entry"
    assert viewer["can_claim_just_entered"] and viewer["verified_shared_experiences"]
    assert first["situation"]["calendar_opportunities"][0]["id"] == "christmas:2031"
    runtime.live.presence.on_disconnect()
    assert (await submit(entry("verified-1", "known-entry"), False))["status"] == "duplicate"
    assert (await submit(entry("verified-repeat", "known-entry"), False))["status"] == "recorded"
    assert "verified-repeat" not in frames
    reply = await submit(Event(event_id="first-chat", platform="mock", room_id="r1", platform_user_id="known-chat",
                               display_name="相同昵称", text="嗨，今天聊什么？"))
    assert reply["current_viewer"]["known_viewer"] and reply["current_viewer"]["greeting_opportunity"] == "first_chat"
    assert not reply["current_viewer"]["can_claim_just_entered"]
    unknown = await submit(Event(event_id="new-id", platform="mock", room_id="r1", platform_user_id="new-id",
                                 display_name="相同昵称", text="你好，我第一次来"))
    assert not unknown["current_viewer"]["known_viewer"] and not unknown["current_viewer"]["verified_shared_experiences"]
    unidentified = await submit(Event(event_id="no-id", platform="mock", room_id="r1", display_name="相同昵称", text="你好，一起聊聊天吧"))
    assert not unidentified["current_viewer"]["known_viewer"] and unidentified["current_viewer"]["greeting_opportunity"] == "ordinary"

    async with runtime.generation_lock:
        queued = await runtime.live.submit(entry("queued", "queued-known"), verified_account_id=account)
        assert queued["status"] == "queued"
        day[0] = datetime(2031, 12, 26, 4, tzinfo=UTC)
    after = await wait_for(lambda: frames.get("queued"))
    assert after["situation"]["calendar_opportunities"] == []
    await wait_for(lambda: not runtime.live.busy)
    await runtime.control("stop")
    # Same exact external identity on a different character cannot inherit the prior character's memories.
    runtime.store.save_character(runtime.store.character() | {"id": "fixture_other_role", "display_name": "另一位角色"})
    runtime.store.set("active_character", "fixture_other_role")
    await runtime.control("start")
    await runtime.live.attach_overlay(Overlay())
    other_role = await submit(Event(event_id="new-role", platform="mock", room_id="r1", platform_user_id="known-chat",
                                    display_name="相同昵称", text="又见面了"))
    assert not other_role["current_viewer"]["known_viewer"] and not other_role["current_viewer"]["verified_shared_experiences"]
