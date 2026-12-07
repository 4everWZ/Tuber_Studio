"""Tests for graceful winding_down shift-end lifecycle, timeouts, and immediate manual stop."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.core.models import Event, Reply
from tuber_studio.live.facade import live_facade
from tuber_studio.live.options import LiveOptions


class _Overlay:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_json(self, msg: dict) -> None:
        self.messages.append(msg)


async def test_winding_down_blocks_new_starts_waits_for_round_then_farewells_and_restores_ops(
    runtime, monkeypatch
):
    now = 1_764_300_000.0
    runtime.operations.configure({"enabled": True}, account_id="900", character=runtime.character)

    created = await runtime.live.live_schedules.create(
        {
            "kind": "duration",
            "duration_minutes": 30,
            "auto_pause_operations": True,
            "session_override": {"options": {"idle": True}},
        },
        now=now,
    )
    assert created["status"] == "active"
    assert runtime.operations.policy()["enabled"] is False
    assert runtime.live.overrides.active() is not None

    # Start an active Draw & Guess round (blocking task)
    runtime.live.draw_and_guess.start_round(trigger_user="观众", duration_sec=120)
    assert runtime.live.draw_and_guess.is_active() is True

    # External farewell submission is forbidden
    with pytest.raises(ValueError, match="告别"):
        await runtime.submit(Event(type="farewell", text="假装下播"))

    # Schedule expiry enters winding_down instead of immediate stop because Draw & Guess is active!
    await runtime.live.live_schedules.tick(now=now + 1800)
    assert runtime.live.state == "winding_down"
    assert runtime.operations.policy()["enabled"] is False
    assert runtime.live.overrides.active() is not None

    # New round / new song / new rotation blocked during winding_down
    song_blocked = await runtime.submit(Event(type="song", display_name="路人", text="夜曲"))
    assert song_blocked["status"] == "filtered"
    await runtime.submit(Event(type="chat", display_name="路人", text="#海龟汤"))
    assert runtime.live.turtle_soup.is_active() is False
    with pytest.raises(ValueError, match="收尾下播"):
        await live_facade(runtime).switch_active_plugin("pvz")

    # Finish Draw & Guess round -> triggers natural LLM farewell -> stopped -> ops restored + overrides cleared
    farewell_seen = False

    async def fake_generate(messages, character, event_id, source_text=None):
        nonlocal farewell_seen
        if any("farewell" in m["content"] for m in messages):
            farewell_seen = True
            return Reply(spoken_text="今晚画画好开心，大家晚安拜拜！", reply_to=[event_id])
        return Reply(spoken_text="恭喜猜中啦！", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate", fake_generate)

    runtime.live.draw_and_guess.stop_round(reason="回合正常结束")
    async with asyncio.timeout(3):
        while runtime.live.state != "stopped":
            await asyncio.sleep(0.02)

    assert farewell_seen is True
    assert runtime.live._last_farewell_text == "今晚画画好开心，大家晚安拜拜！"
    assert runtime.live.state == "stopped"
    assert runtime.live.overrides.active() is None
    assert runtime.operations.policy()["enabled"] is True


async def test_winding_down_timeout_forces_completion_and_manual_stop_stays_immediate(runtime):
    await runtime.control("start")
    runtime.live.set_options(LiveOptions(wind_down_timeout_minutes=1))
    runtime.live.turtle_soup.start_round(trigger_user="观众")
    assert runtime.live.turtle_soup.is_active() is True

    await runtime.control("wind_down")
    assert runtime.live.state == "winding_down"

    # Simulate timeout deadline elapsed
    runtime.live._wind_down["deadline_at"] = time.time() - 1.0
    async with asyncio.timeout(3):
        while runtime.live.state != "stopped":
            await asyncio.sleep(0.02)
    assert runtime.live.state == "stopped"
    assert runtime.live.turtle_soup.is_active() is False

    # Manual stop and mute remain immediate even when a blocking round is active
    await runtime.control("start")
    runtime.live.draw_and_guess.start_round(trigger_user="主播")
    await runtime.control("mute")
    assert runtime.live.muted is True
    await runtime.control("stop")
    assert runtime.live.state == "stopped"
    assert runtime.live.draw_and_guess.is_active() is False


def test_wind_down_rest_route_and_status_exposure(settings):
    with TestClient(create_app(settings)) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        client.post("/api/v1/live/start").raise_for_status()

        # Keep Draw & Guess active so wind_down stays observable via HTTP
        client.post("/api/v1/live/draw-and-guess/start", json={"use_llm": False}).raise_for_status()
        wd = client.post("/api/v1/live/wind_down", json={"reason": "准备休息"}).raise_for_status().json()
        assert wd["state"] == "winding_down"
        assert wd["winding_down"]["active"] is True
        assert wd["blocking_tasks"]

        studio = client.get("/api/v1/live/studio").raise_for_status().json()
        assert studio["winding_down"]["active"] is True
        assert "plugins" in studio

        shows = client.get("/api/v1/live/shows/status").raise_for_status().json()
        assert shows["winding_down"]["active"] is True
        assert "plugins" in shows

        # Immediate stop cleans up before client exits
        client.post("/api/v1/live/stop").raise_for_status()
