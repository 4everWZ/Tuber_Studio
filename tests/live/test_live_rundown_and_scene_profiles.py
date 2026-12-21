"""Tests for dual OBS scene layouts, live poll enhancements, Rundown engine, and fine-grained settings."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.core.models import Event
from tuber_studio.live.activity_filter import LiveActivityFilter, LivePoll
from tuber_studio.live.facade import live_facade
from tuber_studio.live.media import default_game_scene, default_karaoke_scene, default_scene
from tuber_studio.live.session.cold_director import ColdRoomDirector
from tuber_studio.live.session.overtime_theater import OvertimeTheater
from tuber_studio.live.session.rundown import GAME_CATALOG, RundownPlan, RundownSegment, build_presets


class _OverlayRecorder:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


def test_three_scene_layouts_and_profile_persistence(runtime):
    chat_def = default_scene()
    karaoke_def = default_karaoke_scene()
    game_def = default_game_scene()
    assert chat_def["background"] == "aqua_journal"
    assert karaoke_def["background"] == "aqua_journal"
    assert game_def["background"] == "transparent"
    assert not any(item["kind"] == "decoration" for item in chat_def["items"])

    avatar = next(item for item in game_def["items"] if item["kind"] == "avatar")
    assert (avatar["x"], avatar["y"], avatar["width"], avatar["height"]) == (1520, 632, 360, 360)
    # Bilibili bottom 88px safe-zone check (y + height <= 992)
    assert all(
        item["x"] + item["width"] <= game_def["width"] and item["y"] + item["height"] <= 992
        for item in game_def["items"]
    )
    assert all(
        item["x"] + item["width"] <= chat_def["width"] and item["y"] + item["height"] <= 992
        for item in chat_def["items"]
    )

    media = runtime.live.media
    assert media.layout_state() == {"active_layout": "chat", "layout_locked": False}
    assert media.scene() == chat_def
    assert media.scene_for("karaoke") == karaoke_def
    assert media.scene_for("game") == game_def

    # Backward compatibility: legacy saved profiles missing "karaoke" get filled with default_karaoke_scene()
    media.store.set("live_scene_profiles", {"chat": chat_def, "game": game_def})
    profiles = media.scene_profiles()
    assert set(profiles["profiles"]) == {"chat", "karaoke", "game"}
    assert profiles["profiles"]["karaoke"] == karaoke_def

    # song_party defaults to karaoke layout
    song_seg = RundownSegment(title="夜间点歌", kind="song_party")
    assert song_seg.obs_layout == "karaoke"
    assert next(g for g in GAME_CATALOG if g["kind"] == "song_party")["default_layout"] == "karaoke"

    custom_game = default_game_scene()
    custom_game["title"] = "星露谷游戏布局"
    assert media.save_scene_for("game", custom_game)["title"] == "星露谷游戏布局"
    # Saving game profile does not overwrite chat or karaoke profiles
    assert media.scene_for("chat")["title"] == chat_def["title"]
    assert media.scene_for("karaoke")["title"] == karaoke_def["title"]

    media.set_layout(layout="karaoke", locked=False)
    assert media.layout_state() == {"active_layout": "karaoke", "layout_locked": False}
    assert media.scene()["title"] == karaoke_def["title"]

    media.set_layout(layout="game", locked=True)
    assert media.layout_state() == {"active_layout": "game", "layout_locked": True}
    assert media.scene()["title"] == "星露谷游戏布局"

    media.set_layout(layout="chat", locked=False)
    assert media.scene()["title"] == chat_def["title"]


def test_realtime_poll_wildcard_and_chinese_aliases():
    filt = LiveActivityFilter()
    assert filt.public_poll() is None

    poll = filt.start_poll(
        LivePoll(
            platform="*",
            room_id="*",
            topic="下一环节玩什么？",
            options=["你画我猜 2.0", "灵魂海龟汤", "继续闲聊"],
            duration_seconds=90,
            fallback_label="无人投票将按默认节目单推进",
        )
    )
    assert poll["fallback_label"] == "无人投票将按默认节目单推进"

    # Real Bilibili danmaku + local mock danmaku both accepted via wildcard
    e1 = Event(platform="bilibili", room_id="223344", platform_user_id="bili-1", text="你画我猜")
    e2 = Event(platform="mock", room_id="debug", platform_user_id="mock-1", text="海龟汤")
    e3 = Event(platform="mock", room_id="debug", platform_user_id="mock-2", text="继续聊")
    e4 = Event(platform="bilibili", room_id="999", platform_user_id="bili-2", text="1")

    assert filt.check_event(e1) == ("filtered", "已计票")
    assert filt.check_event(e2) == ("filtered", "已计票")
    assert filt.check_event(e3) == ("filtered", "已计票")
    assert filt.check_event(e4) == ("filtered", "已计票")

    pub = filt.public_poll()
    assert pub is not None
    assert pub["total_votes"] == 4
    assert pub["counts"] == {"你画我猜 2.0": 2, "灵魂海龟汤": 1, "继续闲聊": 1}
    assert 0 < pub["remaining_seconds"] <= 90.0
    assert pub["phase"] == "started"


@pytest.mark.asyncio
async def test_rundown_opening_vote_fallback_continue_chat_and_graceful_finish(runtime):
    assert len(GAME_CATALOG) == 6
    presets = build_presets()
    assert [p["id"] for p in presets] == ["multi_game_chat", "device_and_shows", "late_night_llm"]

    player = _OverlayRecorder()
    await runtime.live.attach_overlay(player)
    await runtime.control("start")

    # 1. Start rundown -> 15m chat opening in chat layout
    t0 = time.time()
    await runtime.live.rundown.start(now=t0)
    st = runtime.live.rundown.state(now=t0)
    assert st["active"] is True
    assert st["current_segment"]["kind"] == "chat"
    assert st["current_segment"]["obs_layout"] == "chat"
    assert st["remaining_seconds"] == pytest.approx(900.0, abs=1.0)
    assert runtime.live.media.layout_state()["active_layout"] == "chat"

    # 2. Opening timer expires -> automatically opens game-pool ballot
    trans = await runtime.live.rundown.tick(now=t0 + 901.0)
    assert trans is not None and trans["transition"] == "vote_opened"
    assert runtime.live.activity_filter.is_poll_active() is True
    assert runtime.live.rundown.state()["status"] == "voting"

    # 3. Vote for "你画我猜" and settle -> launches show & switches OBS layout to "game"
    await runtime.submit(Event(platform="mock", room_id="debug", platform_user_id="v1", text="你画我猜"))
    settled = await runtime.live.rundown.settle_vote(now=t0 + 920.0)
    assert settled["fallback"] is False
    assert settled["chosen_kind"] == "draw_and_guess"
    assert settled["scene_changed"] is True
    assert runtime.live.media.layout_state()["active_layout"] == "game"
    assert runtime.live.draw_and_guess.is_active() is True

    # 4. Graceful finish waits while draw_and_guess is still active
    seg_end = runtime.live.rundown.segment_end_at
    assert seg_end is not None
    waiting = await runtime.live.rundown.tick(now=seg_end + 1.0)
    assert waiting is None
    assert runtime.live.rundown.state()["waiting_graceful_finish"] is True
    assert runtime.live.rundown.state()["current_segment"]["kind"] == "draw_and_guess"

    # Once active round finishes, next tick advances cleanly
    runtime.live.draw_and_guess.stop_round()
    advanced = await runtime.live.rundown.tick(now=seg_end + 2.0)
    assert advanced is not None
    assert runtime.live.rundown.state()["waiting_graceful_finish"] is False

    # 5. Empty vote falls back cleanly into next default plan segment
    await runtime.live.rundown.start(now=t0 + 3000.0)
    await runtime.live.rundown.open_game_vote(now=t0 + 3010.0)
    empty_settled = await runtime.live.rundown.settle_vote(now=t0 + 3110.0)
    assert empty_settled["fallback"] is True
    assert runtime.live.rundown.state()["current_segment"]["kind"] == "draw_and_guess"
    assert runtime.live.media.layout_state()["active_layout"] == "game"

    # 6. "继续闲聊" winning extends chat (+15m, chat layout)
    await runtime.live.rundown.open_game_vote(now=t0 + 3200.0)
    await runtime.submit(Event(platform="bilibili", room_id="999", platform_user_id="v2", text="继续聊"))
    chat_won = await runtime.live.rundown.settle_vote(now=t0 + 3210.0)
    assert chat_won["fallback"] is False
    assert chat_won["chosen_kind"] == "chat"
    assert runtime.live.media.layout_state()["active_layout"] == "chat"
    assert runtime.live.rundown.state(now=t0 + 3210.0)["remaining_seconds"] == pytest.approx(900.0, abs=1.0)

    # 7. Layout lock blocks auto layout switching
    runtime.live.media.set_layout(layout="chat", locked=True)
    await runtime.live.rundown.jump(index=1, now=t0 + 3300.0)
    assert runtime.live.media.layout_state()["active_layout"] == "chat"


@pytest.mark.asyncio
async def test_barrage_rundown_commands_and_runner_scene_push(runtime):
    runtime.settings.data["queue_limit"] = 20
    player = _OverlayRecorder()
    await runtime.live.attach_overlay(player)
    await runtime.control("start")

    # Configure vote_trigger_threshold = 2
    plan = runtime.live.rundown.plan()
    plan = RundownPlan.model_validate(
        plan.model_dump()
        | {
            "chat_entry": plan.chat_entry.model_dump() | {"vote_trigger_threshold": 2},
        }
    )
    runtime.live.rundown.save_plan(plan)
    await runtime.live.rundown.start()

    # First #投票选游戏 reaches 1/2 -> does not open poll yet
    r1 = await runtime.submit(Event(type="chat", platform_user_id="u1", display_name="水友1", text="#投票选游戏"))
    assert r1["status"] == "queued"
    assert runtime.live.activity_filter.is_poll_active() is False

    # Second unique viewer #换游戏 reaches 2/2 -> opens game vote
    r2 = await runtime.submit(Event(type="chat", platform_user_id="u2", display_name="水友2", text="#换游戏"))
    assert r2["status"] == "queued"
    assert runtime.live.activity_filter.is_poll_active() is True

    # Settle into draw_and_guess (game layout), then test #继续聊 switching back to chat + pushing WS scene
    await runtime.submit(Event(type="chat", platform_user_id="u3", display_name="水友3", text="1"))
    await runtime.live.rundown.settle_vote()
    assert runtime.live.media.layout_state()["active_layout"] == "game"
    player.messages.clear()

    r3 = await runtime.submit(Event(type="chat", platform_user_id="u4", display_name="水友4", text="#继续聊"))
    assert r3["status"] == "queued"
    assert runtime.live.media.layout_state()["active_layout"] == "chat"
    assert any(m.get("type") == "scene" and m["scene"]["background"] == "aqua_journal" for m in player.messages)


def test_cold_director_and_overtime_fine_config_methods():
    director = ColdRoomDirector(now=100.0)
    cfg = director.configure(
        {
            "tier1_delay_sec": 30,
            "tier2_delay_sec": 120,
            "tier3_delay_sec": 480,
            "tier1_cooldown_sec": 45,
            "tier2_cooldown_sec": 90,
            "tier3_cadence_sec": 180,
        }
    )
    assert cfg["tier1_delay_sec"] == 30.0
    assert director.current_tier(135.0) == 1
    assert director.current_tier(225.0) == 2

    with pytest.raises(ValueError):
        director.configure({"tier1_delay_sec": 500, "tier2_delay_sec": 100})

    ot = OvertimeTheater()
    ot.configure({"gift_coin_multiplier": 2.5, "chat_base_energy": 8.0, "default_base_duration_minutes": 45})
    st = ot.start_window(now=1000.0)
    assert st["base_duration_minutes"] == 45
    res = ot.on_gift(user_id="u1", display_name="粉丝", gift_name="灯牌", coins=40, now=1010.0)
    assert res is not None and res["extended"] is True


def test_live_rundown_scene_profiles_and_fine_settings_routes(settings):
    with TestClient(create_app(settings)) as client:
        # Unauthenticated check
        assert client.get("/api/v1/live/scene/profiles").status_code == 401
        assert client.get("/api/v1/live/rundown").status_code == 401
        assert client.get("/api/v1/live/fine-settings").status_code == 401

        client.post("/api/v1/system/auth/overlay", json={"token": settings.overlay_token}).raise_for_status()
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()

        # Scene profiles + 3-layout PUT/GET/default/view
        profiles = client.get("/api/v1/live/scene/profiles").raise_for_status().json()
        assert profiles["active_layout"] == "chat"
        assert set(profiles["profiles"]) == {"chat", "karaoke", "game"}
        assert profiles["profiles"]["chat"]["background"] == "aqua_journal"
        assert profiles["profiles"]["karaoke"]["background"] == "aqua_journal"
        assert profiles["profiles"]["game"]["background"] == "transparent"

        karaoke_scene = client.get("/api/v1/live/scene/default?layout=karaoke").raise_for_status().json()
        assert karaoke_scene["title"] == "浅海听歌会"

        game_scene = client.get("/api/v1/live/scene/default?layout=game").raise_for_status().json()
        game_scene["title"] = "定制游戏HUD"
        client.put("/api/v1/live/scene?layout=game", json=game_scene).raise_for_status()

        # View respects ?layout=game even while active_layout is chat
        view_game = client.get("/api/v1/live/view?layout=game", headers={"Authorization": ""}).raise_for_status().json()
        assert view_game["scene"]["title"] == "定制游戏HUD"
        assert view_game["scene_layout"]["active_layout"] == "chat"

        # Toggle layout & lock
        layout_res = client.post("/api/v1/live/scene/layout", json={"layout": "game", "locked": True}).raise_for_status().json()
        assert layout_res["active_layout"] == "game" and layout_res["layout_locked"] is True
        client.post("/api/v1/live/scene/layout", json={"layout": "chat", "locked": False}).raise_for_status()

        # Fine settings GET/PUT
        fine = client.get("/api/v1/live/fine-settings").raise_for_status().json()
        assert set(fine) == {"cold_director", "overtime", "draw_and_guess", "turtle_soup"}
        updated_fine = client.put(
            "/api/v1/live/fine-settings",
            json={
                "cold_director": {"tier1_delay_sec": 60},
                "overtime": {"gift_coin_multiplier": 2.0},
                "draw_and_guess": {"hint_l2_ratio": 0.4, "duration_sec": 90},
                "turtle_soup": {"max_questions": 25},
            },
        ).raise_for_status().json()
        assert updated_fine["cold_director"]["tier1_delay_sec"] == 60.0
        assert updated_fine["overtime"]["gift_coin_multiplier"] == 2.0
        assert updated_fine["draw_and_guess"]["duration_sec"] == 90
        assert updated_fine["turtle_soup"]["max_questions"] == 25

        # Rundown CRUD + live control + vote flow
        client.post("/api/v1/live/start").raise_for_status()
        rd = client.get("/api/v1/live/rundown").raise_for_status().json()
        assert len(rd["presets"]) == 3 and len(rd["game_catalog"]) == 6

        # Apply preset & save custom plan
        preset_plan = rd["presets"][1]["plan"]
        saved_rd = client.put("/api/v1/live/rundown", json=preset_plan).raise_for_status().json()
        assert saved_rd["plan"]["name"] == "游戏实机+互动→闲聊"

        started_rd = client.post("/api/v1/live/rundown/start", json={}).raise_for_status().json()
        assert started_rd["state"]["active"] is True
        assert started_rd["state"]["current_segment"]["obs_layout"] == "chat"

        paused_rd = client.post("/api/v1/live/rundown/pause").raise_for_status().json()
        assert paused_rd["state"]["paused"] is True
        resumed_rd = client.post("/api/v1/live/rundown/resume").raise_for_status().json()
        assert resumed_rd["state"]["paused"] is False

        # Open vote -> verify shows/status exposes live poll counts -> cast vote -> settle
        voted_rd = client.post("/api/v1/live/rundown/vote-now").raise_for_status().json()
        assert voted_rd["poll"]["phase"] == "started"
        client.post("/api/v1/live/mock-event", json={"text": "1", "platform_user_id": "voter-1"}).raise_for_status()

        shows = client.get("/api/v1/live/shows/status", headers={"Authorization": ""}).raise_for_status().json()
        assert set(shows) >= {
            "character",
            "draw_and_guess",
            "turtle_soup",
            "roast_radio",
            "cold_director",
            "overtime",
            "poll",
            "rundown",
            "scene_layout",
        }
        assert shows["poll"]["total_votes"] == 1
        assert shows["rundown"]["active"] is True

        settled = client.post("/api/v1/live/rundown/settle-vote").raise_for_status().json()
        assert settled["fallback"] is False
        assert settled["state"]["current_segment"]["obs_layout"] == "game"

        # Jump, extend-chat, next, stop
        jumped = client.post("/api/v1/live/rundown/jump", json={"index": 0}).raise_for_status().json()
        assert jumped["state"]["current_index"] == 0
        extended = client.post("/api/v1/live/rundown/extend-chat", json={"minutes": 15}).raise_for_status().json()
        assert extended["state"]["remaining_seconds"] > 1500
        nxt = client.post("/api/v1/live/rundown/next", json={"force": True}).raise_for_status().json()
        assert nxt["state"]["current_index"] == 1
        stopped = client.post("/api/v1/live/rundown/stop").raise_for_status().json()
        assert stopped["state"]["active"] is False

        # Facade smoke check
        assert set(live_facade(client.app.state.runtime).shows_status()) >= {
            "poll",
            "rundown",
            "scene_layout",
        }


def test_rundown_custom_times_adjust_and_overrides(settings):
    with TestClient(create_app(settings)) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        client.post("/api/v1/live/start").raise_for_status()

        # Cannot adjust time before rundown starts
        inactive_adj = client.post("/api/v1/live/rundown/adjust-time", json={"delta_minutes": 5})
        assert inactive_adj.status_code == 400

        rd = client.get("/api/v1/live/rundown").raise_for_status().json()
        custom_plan = rd["plan"]
        custom_plan["enabled_games"] = ["roast_radio", "song_party"]
        custom_plan["chat_entry"]["opening_chat_minutes"] = 1
        custom_plan["chat_entry"]["poll_duration_seconds"] = 20
        custom_plan["chat_entry"]["extend_chat_minutes"] = 8
        custom_plan["chat_entry"]["default_game_duration_minutes"] = 32
        custom_plan["segments"] = [
            {
                "id": "seg-1m",
                "title": "极速开场",
                "kind": "chat",
                "duration_minutes": 1,
                "obs_layout": "chat",
                "auto_start_show": False,
                "graceful_finish": False,
                "settings": {},
            },
            {
                "id": "seg-360m",
                "title": "超长耐久",
                "kind": "draw_and_guess",
                "duration_minutes": 360,
                "obs_layout": "game",
                "auto_start_show": False,
                "graceful_finish": False,
                "settings": {},
            },
        ]
        saved = client.put("/api/v1/live/rundown", json=custom_plan).raise_for_status().json()
        assert saved["plan"]["chat_entry"]["opening_chat_minutes"] == 1
        assert saved["plan"]["chat_entry"]["extend_chat_minutes"] == 8
        assert saved["plan"]["chat_entry"]["default_game_duration_minutes"] == 32
        assert saved["plan"]["segments"][1]["duration_minutes"] == 360

        started = client.post("/api/v1/live/rundown/start", json={}).raise_for_status().json()
        assert 45 <= started["state"]["remaining_seconds"] <= 65

        # Adjust +5m, -2m, and set_remaining_minutes=12 (also while paused)
        plus5 = client.post("/api/v1/live/rundown/adjust-time", json={"delta_minutes": 5}).raise_for_status().json()
        assert 340 <= plus5["state"]["remaining_seconds"] <= 365
        minus2 = client.post("/api/v1/live/rundown/adjust-time", json={"delta_minutes": -2}).raise_for_status().json()
        assert 220 <= minus2["state"]["remaining_seconds"] <= 245

        client.post("/api/v1/live/rundown/pause").raise_for_status()
        paused_set = client.post(
            "/api/v1/live/rundown/adjust-time", json={"set_remaining_minutes": 12}
        ).raise_for_status().json()
        assert paused_set["state"]["paused"] is True
        assert paused_set["state"]["remaining_seconds"] == pytest.approx(720.0, abs=1.0)
        client.post("/api/v1/live/rundown/resume").raise_for_status()

        # Custom extend-chat default (uses chat_entry.extend_chat_minutes=8 when omitted) & explicit override
        ext_default = client.post("/api/v1/live/rundown/extend-chat", json={}).raise_for_status().json()
        assert ext_default["state"]["remaining_seconds"] >= 720 + 8 * 60 - 5
        ext_explicit = client.post("/api/v1/live/rundown/extend-chat", json={"minutes": 3}).raise_for_status().json()
        assert ext_explicit["state"]["remaining_seconds"] >= 720 + 11 * 60 - 10

        # Custom vote-now duration_seconds override & voted game not in plan.segments uses default_game_duration_minutes (32m)
        voted = client.post("/api/v1/live/rundown/vote-now", json={"duration_seconds": 30}).raise_for_status().json()
        assert voted["poll"]["duration"] == pytest.approx(30.0)
        client.post("/api/v1/live/mock-event", json={"text": "1", "platform_user_id": "v-custom-1"}).raise_for_status()
        settled = client.post("/api/v1/live/rundown/settle-vote").raise_for_status().json()
        assert settled["state"]["current_segment"]["kind"] == "roast_radio"
        assert settled["state"]["current_segment"]["duration_minutes"] == 32

        # Chat vote winning uses extend_chat_minutes=8
        client.post("/api/v1/live/rundown/vote-now", json={"duration_seconds": 25}).raise_for_status()
        client.post("/api/v1/live/mock-event", json={"text": "继续聊", "platform_user_id": "v-custom-2"}).raise_for_status()
        settled_chat = client.post("/api/v1/live/rundown/settle-vote").raise_for_status().json()
        assert settled_chat["state"]["current_segment"]["kind"] == "chat"
        assert 7 * 60 + 50 <= settled_chat["state"]["remaining_seconds"] <= 8 * 60 + 2

        # #继续聊 barrage command uses extend_chat_minutes=8 (reset cooldown to simulate separate interval)
        client.app.state.runtime.live.rundown._last_chat_extend_at = 0.0
        client.post("/api/v1/live/mock-event", json={"text": "#继续聊", "platform_user_id": "v-custom-3"}).raise_for_status()
        after_barrage = client.get("/api/v1/live/rundown").raise_for_status().json()
        assert after_barrage["state"]["remaining_seconds"] >= 15 * 60 + 45


@pytest.mark.asyncio
async def test_autonomous_program_poll_preference_last_second_flip_and_commitment_guard(
    runtime, store, monkeypatch
):
    import asyncio
    import json

    from tuber_studio.core.models import Reply
    from tuber_studio.live.session.cognitive_brain import CognitiveBrief
    from tuber_studio.live.session.poll_director import POLL_CUE_PLATFORM

    async def _wait_for(predicate, *, timeout: float = 3.0):
        async with asyncio.timeout(timeout):
            while not (val := predicate()):
                await asyncio.sleep(0.01)
            return val

    await runtime.control("start")
    overlay = _OverlayRecorder()
    owner = await runtime.live.attach_overlay(overlay)

    # Confirm NO rundown, show, topic, challenge, or poll is running yet (idle program state)
    assert runtime.live.rundown.active is False
    assert runtime.live.draw_and_guess.is_active() is False
    assert runtime.live.turtle_soup.is_active() is False
    assert runtime.live.roast_radio.is_active() is False
    assert runtime.live.activity_filter.is_poll_active() is False

    # Set session goal to drive poll preference naturally (character-agnostic)
    runtime.live.cognitive_brain.brief = CognitiveBrief(
        revision=1,
        updated_at=time.time(),
        active_goal="今晚想和大家一起玩你画我猜",
        plan_steps=["先热聊再开你画我猜"],
        emotional_stance="cheerful",
    )

    # 1. Discover & invoke live_program actions through the REAL LiveLookup JSON tool interface
    #    even when no show is running yet, and verify fulfill_commitment is NEVER exposed to LLM.
    captured_tool_calls: list[tuple[list[dict], dict]] = []
    json_turns = iter([
        {
            "spoken_text": "我们来聊聊深夜宵夜话题吧。",
            "reply_to": ["ev-init-topic"],
            "plugin_intent": {
                "plugin_id": "live_program",
                "action": "propose_topic",
                "params": {"topic": "深夜宵夜聊什么", "angle": "甜口还是咸口"},
            },
        },
        {
            "spoken_text": "顺手开个十分钟连胜小挑战！",
            "reply_to": ["ev-init-challenge"],
            "plugin_intent": {
                "plugin_id": "live_program",
                "action": "propose_challenge",
                "params": {"title": "三轮快猜挑战", "goal": "连续猜中三题", "target_count": 3},
            },
        },
        {
            "spoken_text": "大家来投票决定下个环节玩什么吧！",
            "reply_to": ["ev-init-poll"],
            "plugin_intent": {
                "plugin_id": "live_program",
                "action": "propose_poll",
                "params": {
                    "topic": "下个环节玩什么",
                    "options": ["你画我猜 2.0", "灵魂海龟汤"],
                    "duration_seconds": 30,
                    "commitment_text": "按投票结果立刻兑现",
                },
            },
        },
    ])

    async def fake_live_json(messages, schema, *, max_tokens):
        captured_tool_calls.append((messages, schema))
        return next(json_turns)

    runtime.llm.generate_live_json = fake_live_json

    for idx, (eid, text) in enumerate((
        ("ev-init-topic", "刚开播聊啥呀"),
        ("ev-init-challenge", "来点小挑战吗"),
        ("ev-init-poll", "咱们投票选一下吧"),
    ), start=1):
        res = await runtime.live.submit(Event(event_id=eid, platform="bilibili", room_id="r1", platform_user_id=f"u-init-{idx}", text=text))
        assert res["status"] == "queued", res
        play = await _wait_for(
            lambda j=res["job_id"]: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] == j), None)
        )
        ack = {"job_id": play["job_id"], "playback_token": play["playback_token"]}
        assert await runtime.live.acknowledge(owner, ack | {"type": "started"})
        assert await runtime.live.acknowledge(owner, ack | {"type": "ended"})
        await _wait_for(lambda: not runtime.live.busy)

    # Verify real model tool schema & prompt exposed live_program actions (including params) and hid fulfill_commitment
    first_msgs, first_schema = captured_tool_calls[0]
    reply_branch = first_schema["oneOf"][0]
    intent_branch = next(
        b for b in reply_branch["properties"]["plugin_intent"]["anyOf"] if b.get("type") == "object"
    )
    assert "live_program" in intent_branch["properties"]["plugin_id"]["enum"]
    assert {"propose_topic", "propose_poll", "propose_challenge", "open_rundown_vote"} <= set(
        intent_branch["properties"]["action"]["enum"]
    )
    assert "fulfill_commitment" not in intent_branch["properties"]["action"]["enum"]
    tool_instruction = first_msgs[-1]["content"]
    assert "live_program.propose_topic" in tool_instruction
    assert "live_program.propose_poll" in tool_instruction
    assert "fulfill_commitment" not in tool_instruction
    snap_msg = next(m["content"] for m in first_msgs if str(m.get("content") or "").startswith("直播间状态快照："))
    first_snap = json.loads(snap_msg.split("：", 1)[1])
    assert any(
        ctx.get("plugin_id") == "live_program" and ctx.get("program_idle") is True
        for ctx in first_snap["world_state"]["plugin_contexts"]
    )

    assert runtime.live.poll_director.active_topic is not None
    assert runtime.live.poll_director.active_topic.topic == "深夜宵夜聊什么"
    assert runtime.live.poll_director.active_challenge is not None
    assert runtime.live.activity_filter.is_poll_active() is True

    # Preference comes from active_goal ("你画我猜")
    poll_pub = runtime.live.activity_filter.public_poll()
    assert poll_pub is not None
    pref = runtime.live.poll_director.build_preference_context(runtime.live, poll_pub)
    assert pref["preferred_option"] == "你画我猜 2.0"

    # 2. Cast votes: 你画我猜 leads 2-1, then test near-deadline triggers AT MOST ONCE (never every second)
    await runtime.live.submit(Event(event_id="v1", platform="bilibili", room_id="r1", platform_user_id="v1", text="1"))
    await runtime.live.submit(Event(event_id="v2", platform="bilibili", room_id="r1", platform_user_id="v2", text="1"))
    await runtime.live.submit(Event(event_id="v3", platform="bilibili", room_id="r1", platform_user_id="v3", text="2"))

    # Move deadline to 7s remaining so near-deadline window fires cleanly
    runtime.live.activity_filter.active_poll["deadline"] = time.monotonic() + 7.0
    runtime.live.poll_director._poll_state[poll_pub["id"]]["last_trigger_at"] = 0.0
    runtime.live.poll_director._poll_state[poll_pub["id"]]["near_deadline_triggered"] = False
    runtime.live.poll_director._poll_state[poll_pub["id"]]["last_total_votes"] = 3
    runtime.live.poll_director._poll_state[poll_pub["id"]]["last_leader"] = "你画我猜 2.0"

    triggers = []
    base_m = time.monotonic()
    for sec in range(10):
        cue = runtime.live.poll_director.evaluate_poll_trigger(runtime.live, now_mono=base_m + sec)
        if cue is not None:
            triggers.append(cue)
    assert len(triggers) == 1
    assert triggers[0]["trigger_kind"] == "near_deadline"
    assert triggers[0]["leader"] == "你画我猜 2.0"

    # 3. Last-second flip before playback discards stale commentary with ZERO play and ZERO history
    started_gen = asyncio.Event()
    release_gen = asyncio.Event()

    async def slow_poll_generate(messages, character, event_id, source_text=None):
        if event_id.startswith("poll_cue:"):
            started_gen.set()
            await release_gen.wait()
            return Reply(spoken_text="看来你画我猜稳赢啦！", reply_to=[event_id])
        return Reply(spoken_text="哇刚才最后几秒真的翻盘了！", reply_to=[event_id])

    monkeypatch.delattr(runtime.llm, "generate_live_json", raising=False)
    monkeypatch.setattr(runtime.llm, "generate", slow_poll_generate)

    cue_ev = Event(
        platform=POLL_CUE_PLATFORM,
        room_id="r1",
        event_id=f"poll_cue:{poll_pub['id']}:near_deadline:1",
        display_name="投票实况",
        type="chat",
        text="投票临近截止，你画我猜领先",
        metadata={"_live_poll_cue": triggers[0]},
    )
    cue_res = await runtime.live._submit(cue_ev, internal=True)
    await asyncio.wait_for(started_gen.wait(), timeout=2.0)

    # Last-second comeback: 2 new voters vote "2" -> 灵魂海龟汤 flips to lead 3-2!
    await runtime.live.submit(Event(event_id="v4", platform="bilibili", room_id="r1", platform_user_id="v4", text="2"))
    await runtime.live.submit(Event(event_id="v5", platform="bilibili", room_id="r1", platform_user_id="v5", text="2"))
    release_gen.set()
    await _wait_for(lambda: store.job(cue_res["job_id"])["status"] == "cancelled")

    assert "翻盘" in (store.job(cue_res["job_id"])["error"] or "")
    assert not any(m.get("type") == "play" and m.get("job_id") == cue_res["job_id"] for m in overlay.messages)
    assert not runtime.live.recall_session_history("稳赢")["turns"]

    # 4. Normal barrage during active poll is still processed cleanly
    chat_res = await runtime.live.submit(
        Event(event_id="normal-during-poll", platform="bilibili", room_id="r1", platform_user_id="u8", text="刚刚是不是翻盘了哈哈")
    )
    assert chat_res["status"] == "queued"
    play_chat = await _wait_for(
        lambda: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] == chat_res["job_id"]), None)
    )
    ack_chat = {"job_id": play_chat["job_id"], "playback_token": play_chat["playback_token"]}
    assert await runtime.live.acknowledge(owner, ack_chat | {"type": "started"})
    assert await runtime.live.acknowledge(owner, ack_chat | {"type": "ended"})
    await _wait_for(lambda: not runtime.live.busy)

    # 5. Settlement uses real counts (3-2 for 灵魂海龟汤), unfulfilled commitment blocks re-voting,
    #    and model CANNOT self-certify fulfillment with only a note or forged receipt.
    settled = runtime.live.finish_poll()
    assert settled["counts"] == {"你画我猜 2.0": 2, "灵魂海龟汤": 3}
    assert settled["winner"] == "灵魂海龟汤"
    assert len(runtime.live.poll_director.pending_commitments()) == 1

    with pytest.raises(ValueError, match="尚未履行"):
        await runtime.live.plugin_registry.execute_plugin_action(
            runtime.live,
            "live_program",
            "propose_poll",
            {"topic": "重投一次", "options": ["A", "B"], "duration_seconds": 30},
        )
    with pytest.raises(ValueError, match="尚未履行"):
        await runtime.live.rundown.open_game_vote()

    # Plain note self-certification, live model intent, and forged receipts are strictly rejected
    from tuber_studio.core.models import LivePluginIntent

    await runtime.live._execute_live_plugin_intent(
        LivePluginIntent(
            plugin_id="live_program",
            action="fulfill_commitment",
            params={"note": "模型尝试自证", "evidence_kind": "operator_manual", "operator_confirmed": True, "operator_actor": "fake"},
        )
    )
    assert len(runtime.live.poll_director.pending_commitments()) == 1
    with pytest.raises(ValueError, match="不能仅凭模型说明"):
        await runtime.live.plugin_registry.execute_plugin_action(
            runtime.live, "live_program", "fulfill_commitment", {"note": "我口头说兑现了"}
        )
    with pytest.raises(ValueError, match="播放回执"):
        await runtime.live.plugin_registry.execute_plugin_action(
            runtime.live,
            "live_program",
            "fulfill_commitment",
            {"evidence_kind": "playback_receipt", "evidence_ref": "forged-job-id"},
        )
    with pytest.raises(ValueError, match="人工结案"):
        await runtime.live.plugin_registry.execute_plugin_action(
            runtime.live,
            "live_program",
            "fulfill_commitment",
            {"evidence_kind": "operator_manual", "note": "缺少人工确认"},
        )
    assert len(runtime.live.poll_director.pending_commitments()) == 1

    # Executing the actual promised plugin (turtle_soup.start_round) binds real plugin_execution evidence
    # and automatically fulfills the commitment, unlocking subsequent polls!
    started_ts = await runtime.live.plugin_registry.execute_plugin_action(
        runtime.live, "turtle_soup", "start_round", {"use_llm": False}
    )
    assert started_ts.get("_receipt_id")
    assert runtime.live.poll_director.pending_commitments() == []
    fulfilled_rec = runtime.live.poll_director.commitments[-1]
    assert fulfilled_rec.status == "fulfilled"
    assert fulfilled_rec.evidence_kind == "plugin_execution"
    assert fulfilled_rec.evidence_ref == started_ts["_receipt_id"]
    runtime.live.turtle_soup.reveal_and_stop()

    # Subsequent manual poll creation remains available once the prior commitment is fulfilled
    manual_next = runtime.live.start_poll(
        LivePoll(topic="兑现后的新投票", options=["选项甲", "选项乙"], duration_seconds=20)
    )
    assert manual_next["phase"] == "started"
    runtime.live.finish_poll()
    await runtime.control("stop")


@pytest.mark.asyncio
async def test_rundown_pause_wind_down_and_voted_show_plugin_failure(runtime, store, monkeypatch):
    import asyncio

    from tuber_studio.core.models import Reply

    async def _wait_for(predicate, *, timeout: float = 3.0):
        async with asyncio.timeout(timeout):
            while not (val := predicate()):
                await asyncio.sleep(0.01)
            return val

    async def fake_generate(messages, character, event_id, source_text=None):
        return Reply(spoken_text="恢复后正常回复观众！", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate", fake_generate)

    overlay = _OverlayRecorder()
    owner = await runtime.live.attach_overlay(overlay)
    await runtime.control("start")
    t0 = time.time()
    await runtime.live.rundown.start(now=t0)
    await runtime.live.rundown.open_game_vote(now=t0 + 10.0)
    await runtime.live.submit(Event(event_id="rv-1", platform="bilibili", room_id="r1", platform_user_id="v1", text="你画我猜"))

    # 1. Pause blocks poll triggers and TTS; queued normal chat waits until resume
    await runtime.control("pause")
    assert runtime.live.rundown.paused is True
    assert runtime.live.poll_director.evaluate_poll_trigger(runtime.live) is None
    paused_chat = await runtime.live.submit(
        Event(event_id="paused-chat-1", platform="bilibili", room_id="r1", platform_user_id="u1", text="暂停期间的正常弹幕")
    )
    assert paused_chat["status"] == "queued"
    await asyncio.sleep(0.1)
    assert not any(m.get("type") == "play" and m.get("job_id") == paused_chat["job_id"] for m in overlay.messages)

    await runtime.control("resume")
    assert runtime.live.rundown.paused is False
    play_resumed = await _wait_for(
        lambda: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] == paused_chat["job_id"]), None)
    )
    ack = {"job_id": play_resumed["job_id"], "playback_token": play_resumed["playback_token"]}
    assert await runtime.live.acknowledge(owner, ack | {"type": "started"})
    assert await runtime.live.acknowledge(owner, ack | {"type": "ended"})
    await _wait_for(lambda: not runtime.live.busy)

    # 2. Voted show plugin failure is isolated, degrades plugin health, and keeps commitment pending
    async def broken_draw_start(*args, **kwargs):
        raise RuntimeError("draw canvas exploded")

    monkeypatch.setattr(runtime.live.draw_and_guess, "start_round_llm", broken_draw_start)
    settled = await runtime.live.rundown.settle_vote(now=t0 + 20.0)
    assert settled["chosen_kind"] == "draw_and_guess"
    assert "RuntimeError" in settled["show_launch_error"]
    health_map = {h.plugin_id: h for h in runtime.live.plugin_registry.health_snapshot(runtime.live)}
    assert health_map["draw_and_guess"].status == "degraded"
    assert len(runtime.live.poll_director.pending_commitments()) == 1

    # Verified operator manual scope clears the failed-launch commitment cleanly
    op_res = await runtime.live.plugin_registry.execute_plugin_action(
        runtime.live,
        "live_program",
        "fulfill_commitment",
        {
            "evidence_kind": "operator_manual",
            "operator_confirmed": True,
            "operator_actor": "operator",
            "note": "人工确认已补救",
        },
    )
    assert op_res["fulfilled"] is True
    assert op_res["commitment"]["evidence_kind"] == "operator_manual"

    # 3. Winding down blocks new polls, challenges, and #投票选游戏, then completes to stopped
    await runtime.control("wind_down")
    assert runtime.live.state == "winding_down"
    with pytest.raises(ValueError, match="收尾下播"):
        await runtime.live.plugin_registry.execute_plugin_action(
            runtime.live, "live_program", "propose_poll", {"topic": "收尾投票", "options": ["甲", "乙"]}
        )
    wd_barrage = await runtime.live.submit(
        Event(event_id="wd-vote-cmd", platform="bilibili", room_id="r1", platform_user_id="u2", text="#投票选游戏")
    )
    assert wd_barrage["status"] == "filtered"

    # Acknowledge farewell to complete wind-down cleanly
    farewell_play = await _wait_for(lambda: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] != play_resumed["job_id"]), None))
    ack_fw = {"job_id": farewell_play["job_id"], "playback_token": farewell_play["playback_token"]}
    assert await runtime.live.acknowledge(owner, ack_fw | {"type": "started"})
    assert await runtime.live.acknowledge(owner, ack_fw | {"type": "ended"})
    await _wait_for(lambda: runtime.live.state == "stopped")
    assert runtime.live.presence.session_id is None
    assert runtime.live.poll_director.pending_commitments() == []
