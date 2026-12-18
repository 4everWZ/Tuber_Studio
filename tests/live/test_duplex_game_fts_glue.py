"""Integration tests for Wave 2 cross-domain glue: DuplexArbiter <-> GameLivestreamService <-> EpisodicFtsIndex."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tuber_studio.core.models import Event
from tuber_studio.live.games.cognitive_planner import GameDeltaEvent
from tuber_studio.persona.memory.fts_index import EpisodicFtsIndex, record_game_milestone
from tuber_studio.persona.memory.recall import recall_history


class _Overlay:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.messages.append(message)


async def _wait_for(predicate, *, timeout: float = 3.0):
    async with asyncio.timeout(timeout):
        while not (result := predicate()):
            await asyncio.sleep(0.01)
        return result


async def test_duplex_arbiter_dispatches_game_directives_and_routes_deltas_to_perception_and_fts(runtime):
    live = runtime.live
    live.state = "live"
    live.session_id = "sess_glue_1"
    live.game_livestream.is_playing = True
    live.game_livestream.active_game_id = "stardew_valley"

    before_watered = sum(
        1 for c in live.game_livestream.get_active_adapter().crops if c["status"] == "watered"
    )
    res = await live._dispatch_game_from_arbiter(
        {
            "kind": "brief_directives",
            "revision": 3,
            "active_goal": "照料春季防风草",
            "directives": ["water_crops"],
        }
    )
    assert res["dispatched"] == 1
    assert res["results"][0]["status"] == "completed"
    after_watered = sum(
        1 for c in live.game_livestream.get_active_adapter().crops if c["status"] == "watered"
    )
    assert after_watered > before_watered

    # Emit a milestone delta and a critical emergency delta through GameLivestreamService.
    milestone_ev = GameDeltaEvent(
        event_id="ms-day-6",
        game_id="stardew_valley",
        kind="day_changed",
        summary="星露谷春季第6天达成首批防风草收获",
        urgency="normal",
        milestone=True,
        epoch=live.game_livestream.control_version,
        delta={"day": 6, "season": "春季"},
        proactive_cue="春季第6天了，首批防风草可以收啦！",
    )
    live.game_livestream.executor._emit_delta(milestone_ev)

    critical_ev = GameDeltaEvent(
        event_id="emerg-wave-1",
        game_id="pvz",
        kind="emergency_wave",
        summary="前线僵尸快冲到第2列了",
        urgency="critical",
        milestone=False,
        epoch=live.game_livestream.control_version,
        proactive_cue="前线僵尸快冲到家门口了！",
    )
    live.game_livestream.executor._emit_delta(critical_ev)

    # Perception queue received both the notable game_delta and the critical p0_interrupt.
    queued = []
    while not live.arbiter._perception_queue.empty():
        queued.append(live.arbiter._perception_queue.get_nowait())
    assert any(sig["kind"] == "game_delta" and sig["notable"] is True for sig in queued)
    p0 = next(sig for sig in queued if sig["kind"] == "p0_interrupt")
    assert p0["metadata"]["_is_owner"] is False
    assert live.last_owner_seen_at is None

    # FTS5 indexed the milestone as `game_milestone` and recall_history finds it in public scope.
    recalled = recall_history(runtime.store, query="防风草收获", scope="public", limit=5)
    assert any(item["origin"] == "game_milestone" and "春季第6天" in item["text"] for item in recalled["items"])


@pytest.mark.parametrize("story", [False, True])
async def test_confirmed_live_speech_indexes_into_episodic_fts_and_milestone_schemas_coexist(runtime, monkeypatch, story):
    live = runtime.live
    overlay = _Overlay()
    owner = await live.attach_overlay(overlay)
    assert owner is not None
    await live.control("start")

    async def _fast_generate_json(messages, schema, *, max_tokens=160, **kwargs):
        return {
            "spoken_text": "这局星露谷我们先把防风草都浇好水！",
            "emotion": "cheerful",
            "animation_id": "talk",
            "reply_to": ["ev_fts_live_1"],
        }

    monkeypatch.setattr(runtime.llm, "generate_json", _fast_generate_json)
    await live.submit(
        Event(
            platform="bilibili",
            room_id=live.session_id,
            event_id="ev_fts_live_1",
            platform_user_id="viewer_99",
            display_name="小蓝",
            type="chat",
            text="主播今天玩什么？",
        )
    )

    play_msg = await _wait_for(
        lambda: next((m for m in overlay.messages if m.get("type") == "play"), None)
    )
    job_id = play_msg["job_id"]
    token = play_msg["playback_token"]
    assert await live.acknowledge(owner, {"type": "started", "job_id": job_id, "playback_token": token})
    if story:
        runtime.store.update_job(job_id, answer_check={"fictional_life": {"public": True, "intent": "北冰洋飞行"} })
    assert not recall_history(runtime.store, query="防风草都浇好水", scope="public", limit=5)["items"]
    assert await live.acknowledge(owner, {"type": "ended", "job_id": job_id, "playback_token": token})
    await _wait_for(lambda: not live.busy)

    turns = live.recall_session_history("防风草都浇好水")["turns"]
    assert turns[0]["fictional_context"] is story and "北冰洋飞行" not in str(turns)
    sessions = runtime.activity_state.snapshot(runtime.character["id"])["recent_live_sessions"]
    assert next(s for s in sessions if s["session_id"] == live.session_id)["completed_turns"] == 1
    other = runtime.activity_state.snapshot(runtime.character["id"], account_id="unrelated")
    assert all(s["session_id"] != live.session_id for s in other["recent_live_sessions"])
    fts_hits = recall_history(runtime.store, query="防风草都浇好水", scope="public", limit=5)
    assert any(item["origin"] == "live_spoken_episode" for item in fts_hits["items"])

    # Verify GameMilestoneStore (`achieved`) + fts_index.record_game_milestone + rebuild_from_store + AlwaysOnActivityService coexist.
    live.game_livestream.milestone_store.save_active_goal("stardew_valley", "下矿收集铜矿石")
    live.game_livestream.milestone_store.record_milestone(
        "stardew_valley",
        "stardew:day:spring:7",
        "春季第7天买下了大背包升级",
        day=7,
        season="春季",
    )
    record_game_milestone(
        runtime.store,
        source_key="pvz:wave:10",
        summary="植物大战僵尸第10波完美通关",
        game_id="pvz",
        character_id=runtime.character["id"],
    )
    counts = EpisodicFtsIndex(runtime.store).rebuild_from_store()
    assert counts["game_milestone"] >= 2
    assert counts["live_spoken_episode"] >= 1
    assert recall_history(runtime.store, query="防风草都浇好水", scope="public", limit=5)["items"]
    row = runtime.store.one(
        "SELECT metadata_json FROM memory_episodic_entries WHERE source_kind='live_spoken_episode' AND source_key=?",
        (job_id,),
    )
    import json
    assert json.loads(row["metadata_json"])["fictional_context"] is story
    assert "北冰洋飞行" not in row["metadata_json"]
    assert not recall_history(runtime.store, query="北冰洋飞行", scope="public", limit=5)["items"]

    # Active goal scratch row must NOT pollute game_milestone episodic recall.
    goal_hits = recall_history(runtime.store, query="铜矿石", scope="public", include_games=True, limit=5)
    assert not any(item["origin"] == "game_milestone" for item in goal_hits["items"])

    # Achieved milestone IS recalled and surfaced in AlwaysOnActivityService.
    ms_hits = recall_history(runtime.store, query="大背包升级", scope="public", limit=5)
    assert any(item["origin"] == "game_milestone" and "大背包升级" in item["text"] for item in ms_hits["items"])

    snap = runtime.activity_state.snapshot(runtime.character["id"], scope="public")
    assert any("大背包升级" in item["summary"] or "完美通关" in item["summary"] for item in snap["game_milestones"])

    await live.control("stop")
