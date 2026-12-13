"""Tests for GiftSemanticsService, LLM non-skipping persona replies, and zero-I/O status short tool."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.core.live_plugins import GiftCatalogConfig, GiftSemanticRule
from tuber_studio.core.models import Event, Reply
from tuber_studio.live.facade import live_facade
from tuber_studio.live.options import LiveOptions


def test_default_gift_catalog_has_zero_hardcoded_oc_items(runtime):
    facade = live_facade(runtime)
    catalog = facade.gift_catalog()
    raw = json.dumps(catalog, ensure_ascii=False)
    for forbidden in ("大肥鱼", "白饭", "本鲸", "Aqua", "小鲸鱼"):
        assert forbidden not in raw
    assert catalog["rules"] == []


async def test_gift_semantics_resolution_gates_and_no_llm_skip(runtime, monkeypatch):
    facade = live_facade(runtime)
    facade.save_gift_catalog(
        GiftCatalogConfig(
            rules=[
                GiftSemanticRule(
                    id="r_coffee",
                    gift_names=["冰美式"],
                    min_coin=10,
                    meaning="给主播续杯咖啡提神",
                    effect_kind="overtime_energy",
                    energy_bonus=120.0,
                    priority=10,
                ),
                GiftSemanticRule(
                    id="r_bomb",
                    gift_names=["樱桃礼花"],
                    min_coin=20,
                    meaning="帮农场浇水支援",
                    effect_kind="plugin_action",
                    target_plugin_id="stardew_valley",
                    action="water_crops",
                    priority=20,
                ),
            ],
            unmatched_default_meaning="感谢观众送来的心意礼物",
        ),
        scope="persistent",
    )

    await runtime.control("start")
    runtime.live.overtime_theater.start_window(base_duration_minutes=60, max_overtime_minutes=60)

    captured_payloads: list[dict] = []

    async def fake_generate(messages, character, event_id, source_text=None):
        user_msg = next(m for m in messages if m["content"].startswith("当前观众消息："))
        payload = json.loads(user_msg["content"].split("：", 1)[1])
        captured_payloads.append(payload)
        return Reply(spoken_text=f"谢谢{payload['display_name']}的礼物！", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate", fake_generate)

    # 1. Gift triggers overtime_energy -> crosses threshold -> overtime_extended -> STILL calls LLM!
    res1 = await runtime.submit(
        Event(
            type="gift",
            display_name="咖啡粉",
            text="加把劲",
            metadata={"gift_name": "冰美式", "price": 10},
        )
    )
    assert res1["status"] == "queued"
    assert runtime.live.overtime_theater.overtime_minutes == 15

    # 2. Gift triggers plugin_action -> executes action + attaches gift_context
    res2 = await runtime.submit(
        Event(
            type="gift",
            display_name="农场主",
            text="浇浇水",
            metadata={"gift_name": "樱桃礼花", "price": 20},
        )
    )
    assert res2["status"] == "queued"

    # 3. Unmatched gift uses unmatched_default_meaning and enters recent_gifts in room_context
    res3 = await runtime.submit(
        Event(
            type="gift",
            display_name="路人甲",
            text="路过送花",
            metadata={"gift_name": "小红花", "price": 1},
        )
    )
    assert res3["status"] == "queued"

    async with asyncio.timeout(3):
        while runtime.live.busy:
            await asyncio.sleep(0.02)

    assert len(captured_payloads) == 3
    assert captured_payloads[0]["gift_context"]["meaning"] == "给主播续杯咖啡提神"
    assert captured_payloads[0]["live_outcome"]["kind"] == "overtime_extended"
    assert captured_payloads[1]["gift_context"]["executed"] is True
    assert captured_payloads[2]["gift_context"]["meaning"] == "感谢观众送来的心意礼物"

    ctx = runtime.live.room_context(Event(type="chat", text="hi").model_dump())
    assert "礼物" in ctx and len(ctx["礼物"]) == 3

    # 4. Winding down blocks side effects in gift_catalog
    await facade.request_wind_down(reason="收尾中")
    blocked_res = await runtime.live.gift_catalog.resolve_and_execute(
        runtime.live,
        Event(type="gift", display_name="晚来观众", metadata={"gift_name": "冰美式", "price": 10}),
        registry=runtime.live.plugin_registry,
    )
    assert blocked_res.executed is False
    assert blocked_res.blocked_reason is not None


async def test_runner_does_not_skip_llm_for_show_starts_and_game_switch(runtime, monkeypatch):
    await runtime.control("start")
    called_kinds: list[str] = []

    async def fake_generate(messages, character, event_id, source_text=None):
        user_msg = next(m for m in messages if m["content"].startswith("当前观众消息："))
        payload = json.loads(user_msg["content"].split("：", 1)[1])
        called_kinds.append(payload["live_outcome"]["kind"])
        return Reply(spoken_text="收到！这就按节目来！", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate", fake_generate)

    await runtime.submit(Event(type="chat", display_name="观众A", text="#玩植物大战僵尸"))
    await runtime.submit(Event(type="chat", display_name="观众B", text="#海龟汤"))
    runtime.live.turtle_soup.reveal_and_stop()
    await runtime.submit(Event(type="chat", display_name="观众C", text="#开辩论 早睡 vs 熬夜"))

    async with asyncio.timeout(3):
        while runtime.live.busy:
            await asyncio.sleep(0.02)

    assert called_kinds == ["game_switch", "turtle_soup_start", "roast_radio_debate"]


async def test_status_tool_submillisecond_and_live_lookup_single_tool_call(runtime):
    facade = live_facade(runtime)
    await runtime.control("start")

    runtime.account_stats.record_snapshot(
        {
            "account_id": "10001",
            "captured_at": time.time(),
            "follower": 4321,
            "following": 18,
            "archive_views": 9876,
            "total_likes": 654,
            "unread": {"reply": 1, "at": 2, "like": 3, "sys_msg": 0, "up": 4},
        }
    )

    t0 = time.perf_counter()
    for section in ("all", "time", "plugins", "schedule", "music", "gifts", "account"):
        snap = facade.room_status_snapshot(section)
        assert snap["section"] == section
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50.0

    t_acct = time.perf_counter()
    acct_snap = facade.room_status_snapshot("account")
    acct_ms = (time.perf_counter() - t_acct) * 1000
    assert acct_ms < 10.0
    assert acct_snap["account"]["available"] is True
    assert acct_snap["account"]["follower"] == 4321

    # LiveLookup exposes status short tool even when web_fetch & weather are off
    calls: list[tuple] = []

    async def fake_live_json(messages, schema, *, max_tokens):
        calls.append((messages, schema))
        if len(calls) == 1:
            return {"status": "plugins"}
        return {"spoken_text": "现在正在直播中哦！", "reply_to": ["ev-status-1"]}

    runtime.llm.generate_live_json = fake_live_json
    runtime.live.set_options(LiveOptions(web_fetch=False, weather=None))

    reply, _ = await runtime.generate_reply(
        "live:" + runtime.live.session_id,
        runtime.character,
        Event(event_id="ev-status-1", text="现在在玩什么？").model_dump(mode="json"),
    )
    assert reply.spoken_text == "现在正在直播中哦！"
    assert len(calls) == 2
    assert any("status" in branch.get("properties", {}) for branch in calls[0][1]["oneOf"])
    assert "本轮取材结果：" in calls[1][0][-1]["content"]
    assert "plugins" in calls[1][0][-1]["content"]
    assert "自然中文口语表达" in calls[1][0][-1]["content"]

    all_snap = facade.room_status_snapshot("all")
    assert all_snap["time"]["local_clock_spoken"]
    assert ":" not in all_snap["time"]["local_clock_spoken"]
    assert all_snap["plugins"]["enabled_plugin_names"]

    # Minimal generate_live stub still works without generate_json
    class _MinimalLiveStub:
        async def generate(self, msgs, char, eid, text):
            raise AssertionError("generate_live should take precedence")

        async def generate_live(self, msgs, char, eid, text):
            return Reply(spoken_text="stub ok", reply_to=[eid])

        async def close(self):
            pass

    runtime.llm = _MinimalLiveStub()
    reply2, _ = await runtime.generate_reply(
        "live:" + runtime.live.session_id,
        runtime.character,
        Event(event_id="ev-stub-1", text="测试stub").model_dump(mode="json"),
    )
    assert reply2.spoken_text == "stub ok"


def test_gift_catalog_and_room_status_routes(settings):
    with TestClient(create_app(settings)) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()

        cat = client.get("/api/v1/live/gifts/catalog").raise_for_status().json()
        assert cat["rules"] == []

        updated = client.put(
            "/api/v1/live/gifts/catalog",
            json={
                "rules": [
                    {
                        "id": "cheer",
                        "gift_names": ["荧光棒"],
                        "min_coin": 1,
                        "meaning": "挥舞荧光棒打call",
                        "effect_kind": "sentiment",
                    }
                ],
                "unmatched_default_meaning": "感谢支持",
            },
        ).raise_for_status().json()
        assert len(updated["rules"]) == 1

        room = client.get("/api/v1/live/room-status?section=gifts").raise_for_status().json()
        assert room["section"] == "gifts"
        assert room["gifts"]["unmatched_default_meaning"] == "感谢支持"
