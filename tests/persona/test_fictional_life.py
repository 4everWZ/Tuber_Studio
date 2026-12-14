from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from tuber_studio.persona.memory.fictional_life import (
    FictionalLifeService,
    LifeSource,
    calendar_opportunities,
    life_window,
)


def test_windows_cross_midnight_and_solstice_dates():
    assert life_window(datetime(2026, 12, 31, 16, tzinfo=UTC), "Asia/Taipei") == ("2026-12-31", "night")
    assert life_window(datetime(2026, 12, 31, 20, tzinfo=UTC), "Asia/Taipei") == ("2026-12-31", "night")
    assert life_window(datetime(2026, 12, 31, 21, tzinfo=UTC), "Asia/Taipei") == ("2027-01-01", "morning")
    for year, day in ((2026, 22), (2027, 22), (2028, 21), (2029, 21)):
        items = calendar_opportunities(datetime(year, 12, day, 4, tzinfo=UTC), "Asia/Taipei")
        assert [item["id"] for item in items] == [f"winter_solstice:{year}"]
        assert items[0]["source"].endswith(f"/{year}e.pdf")
    assert calendar_opportunities(datetime(2030, 12, 22, 4, tzinfo=UTC), "Asia/Taipei") == []
    assert calendar_opportunities(datetime(2028, 12, 21, 4, tzinfo=UTC), "UTC") == []
    assert calendar_opportunities(datetime(2031, 12, 25, 4, tzinfo=UTC), "Asia/Taipei")[0]["title"] == "圣诞节"


async def test_life_is_idempotent_scoped_and_preserves_intent(store):
    service = FictionalLifeService(store)
    calls = []
    async def generate(material):
        calls.append(material)
        return {"event": "她在虚构的屋子里布置纸星星", "next_intent": "明天继续画贺卡"}
    character = {"id": "whale", "version": 1}
    args = dict(account_id="a", character=character, timezone="Asia/Taipei", generator=generate,
                still_authorized=lambda: True)
    now = datetime(2026, 12, 25, 4, tzinfo=UTC)
    first = await service.advance(now=now, **args)
    again = await service.advance(now=now, **args)
    assert first == again and len(calls) == 1
    assert calls[0]["fictional"] and calls[0]["opportunities"][0]["title"] == "圣诞节"
    result = service.public_sources("whale", 2, account_id="a")
    assert result[0]["fictional"] and result[0]["character_version"] == 1
    assert service.public_sources("whale", 1, account_id="b") == []
    assert service.public_sources("other", 1, account_id="a") == []
    await service.advance(now=datetime(2026, 12, 26, 4, tzinfo=UTC), **args)
    assert calls[-1]["previous_intent"] == "明天继续画贺卡"
    service.set_visibility(first["event_id"], account_id="a", character_id="whale", public_allowed=False)
    assert service.public_sources("whale", 1, account_id="a") == []
    assert service.snapshot(account_id="a", character_id="whale", public=True)["next_intent"] == ""


async def test_life_empty_and_revoked_work_does_not_commit(store):
    service = FictionalLifeService(store)
    allowed = [True]
    async def generate(material):
        allowed[0] = False
        return {"event": "不应保存"}
    args = dict(account_id="a", character={"id": "whale", "version": 1},
                now=datetime(2026, 1, 1, tzinfo=UTC), timezone="Asia/Taipei",
                generator=generate, still_authorized=lambda: allowed[0])
    with pytest.raises(PermissionError):
        await service.advance(**args)
    assert service.snapshot(account_id="a", character_id="whale")["events"] == []
    allowed[0] = True
    async def no_event(material):
        return {"event": "", "next_intent": ""}
    args["generator"] = no_event
    assert (await service.advance(**args))["event_id"] is None


async def test_owner_source_never_becomes_public_and_is_not_reused(store):
    service = FictionalLifeService(store)
    seen = []
    async def generate(material):
        seen.append(material)
        return {"event": "虚构事件", "next_intent": "私密后续"}
    common = dict(account_id="a", character={"id": "whale", "version": 1},
                  timezone="Asia/Shanghai", generator=generate, still_authorized=lambda: True)
    private = await service.advance(now=datetime(2026, 12, 22, 4, tzinfo=UTC),
        sources=(LifeSource(id="owner:1", text="私密材料", scope="owner"),), **common)
    assert seen[0]["opportunities"][0]["title"] == "冬至"
    with pytest.raises(ValueError):
        service.set_visibility(private["event_id"], account_id="a", character_id="whale", public_allowed=True)
    await service.advance(now=datetime(2026, 12, 23, 4, tzinfo=UTC), **common)
    assert seen[1]["previous_intent"] == "" and seen[1]["recent_fiction"] == []


async def test_heartbeat_uses_existing_lane_once_and_respects_switch(runtime, monkeypatch):
    from tuber_studio.agent.heartbeat.state import run_always_on_maintenance
    from tuber_studio.core.control_plane import ControlOp
    from tuber_studio.persona.control_specs import PersonaControlProvider

    calls = []
    async def generate(messages, schema, **kwargs):
        calls.append(messages)
        return {"event": "今天画了一张虚构贺卡", "next_intent": "明天继续"}
    monkeypatch.setattr(runtime.operation_llm, "generate_json", generate)
    monkeypatch.setattr(runtime.activity_state, "snapshot", lambda *args, **kwargs: {
        "recent_watches": [{"bvid": "BVpartial", "title": "尚未看完"}],
        "recent_dynamics": [{"id": 1, "content": "旧动态的独特文风"}], "game_milestones": [],
    })
    controls = PersonaControlProvider()
    await controls.apply_op(runtime, ControlOp(domain="persona", target="memory_dreaming_enabled", value=False),
                            scope="persistent")
    now = datetime(2026, 12, 25, 4, tzinfo=UTC).timestamp()
    args = dict(char_id=runtime.character["id"], account_id="", now=now, last_dreaming_at=None)
    await run_always_on_maintenance(runtime, runtime.store, **args)
    assert not calls
    await controls.apply_op(runtime, ControlOp(domain="persona", target="fictional_life_enabled", value=True),
                            scope="persistent")
    first, _ = await run_always_on_maintenance(runtime, runtime.store, **args)
    second, _ = await run_always_on_maintenance(runtime, runtime.store, **args)
    assert len(calls) == 1 and first["fictional_life"]["event_id"] == second["fictional_life"]["event_id"]
    assert "旧动态的独特文风" not in str(calls[0]) and "尚未看完" not in str(calls[0])
    await controls.apply_op(runtime, ControlOp(domain="persona", target="fictional_life_enabled", value=False),
                            scope="persistent")
    await run_always_on_maintenance(runtime, runtime.store, **(args | {"now": now + 86400}))
    assert len(calls) == 1


async def test_public_memory_withdrawal_hides_dependent_story(runtime):
    memory = runtime.unified_memory.add_memory("喜欢纸星星", scope="public", character_id=runtime.character["id"])
    service = FictionalLifeService(runtime.store)
    async def generate(material):
        return {"event": "虚构地折了纸星星", "next_intent": "再折一颗"}
    created = await service.advance(account_id="", character=runtime.character,
        now=datetime(2026, 12, 25, 4, tzinfo=UTC), timezone="Asia/Shanghai", generator=generate,
        still_authorized=lambda: True,
        sources=(LifeSource(id="public_memory:" + memory["id"], text=memory["content"], scope="public"),))
    assert created["event_id"] and service.public_sources(runtime.character["id"], 1, account_id="")
    runtime.store.execute("UPDATE memories SET active=0 WHERE id=?", (memory["id"],))
    assert service.public_sources(runtime.character["id"], 1, account_id="") == []
    assert service.snapshot(account_id="", character_id=runtime.character["id"], public=True)["next_intent"] == ""


def test_bound_old_event_is_not_lost_to_recent_limit(store):
    service = FictionalLifeService(store)
    with store.db as db:
        db.executemany("INSERT INTO fictional_life_events VALUES(?,?,?,?,?,?,?,?,0,1)", [
            (str(index), "a", "whale", 1, f"故事{index}", float(index), '{"sources":[],"parents":[]}', 1)
            for index in range(110)
        ])
    assert len(service.public_sources("whale", 1, account_id="a")) == 100
    old = service.public_sources("whale", 1, account_id="a", bound_ids=("fictional_life:0",))
    assert [row["text"] for row in old] == ["故事0"]


async def test_story_visibility_at_owner_chat_and_live_delivery(settings, monkeypatch):
    from tuber_studio.app import create_app
    from tuber_studio.core.models import Event, Reply
    from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY
    from tuber_studio.persona.memory.daily import MemoryChanged

    app = create_app(settings)
    runtime = app.state.runtime
    runtime.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    account = app.state.operator_chat.context.account()
    character = runtime.character
    role_id = character["id"]
    life = runtime.fictional_life
    public_line = "折了鲸鱼贺卡"
    private_line = "给纸箱里的钟表画私人徽章"

    async def public_story(_):
        return {"event": public_line, "next_intent": "画窗边松树"}

    async def private_story(_):
        return {"event": private_line, "next_intent": "留给自己"}

    arguments = {
        "account_id": account, "character": character, "timezone": "Asia/Taipei", "still_authorized": lambda: True,
    }
    public = await life.advance(now=datetime(2026, 12, 24, 4, tzinfo=UTC), generator=public_story, **arguments)
    await life.advance(
        now=datetime(2026, 12, 25, 4, tzinfo=UTC), generator=private_story, **arguments,
        sources=(LifeSource(id="owner:example", text="私有故事来源", scope="owner"),),
    )
    chat_frames = []
    live_frames = []

    async def chat(messages, schema, **kwargs):
        if schema.get("title") == "TurnRoute":
            return {"route": "chat", "action": "chat"}
        chat_frames.append(str(messages))
        return {"reply_markdown": "我有些故事想讲。"}

    async def live(messages, character, event_id, source_text=None):
        live_frames.append(str(messages))
        if source_text == "开始前撤回故事":
            life.set_visibility(public["event_id"], account_id=account, character_id=role_id, public_allowed=False)
        return Reply(spoken_text="我刚在想一张贺卡。", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", chat, raising=False)
    monkeypatch.setattr(runtime.llm, "generate", live)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            data = {"message": "最近故事里的你在忙什么？", "request_id": str(uuid4())}
            (await client.post("/api/v1/agent/chat", json=data)).raise_for_status()
            assert public_line in chat_frames[-1] and private_line in chat_frames[-1]
            assert "角色故事里的虚构日常" in chat_frames[-1]
            temporary = data | {"request_id": str(uuid4()), "temporary": True}
            (await client.post("/api/v1/agent/chat", json=temporary)).raise_for_status()
            assert public_line not in chat_frames[-1] and private_line not in chat_frames[-1]

        await runtime.control("start")
        scope = "live:" + runtime.live.session_id
        event = Event(event_id="story-live", text="请讲一段故事里的日常").model_dump(mode="json") | {"account_id": account}
        _, audit = await runtime.generate_reply(scope, character, event)
        assert public_line in live_frames[-1] and private_line not in live_frames[-1]
        assert audit["memory_kind"] == "derived_reply" and audit["fictional_life"]["public"] is True
        with pytest.raises(MemoryChanged, match="可见性"):
            await runtime.generate_reply(scope, character, event | {"text": "开始前撤回故事"})
        await runtime.generate_reply(scope, character, event)
        assert public_line not in live_frames[-1] and private_line not in live_frames[-1]
    finally:
        await app.state.bilibili_account.adapter.close()
        app.state.store.close()
