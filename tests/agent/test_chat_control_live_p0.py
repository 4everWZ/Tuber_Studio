"""End-to-end P0 live chat control tests (Stage-1 -> Stage-2 -> preview/confirm/SSE/undo/stop/schedule)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from uuid import uuid4

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat import router as turn_router
from tuber_studio.app import create_app
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.live.facade import live_facade

CHAT = "/api/v1/agent/chat"


def _operator_chat_from_app(app):
    events_route = next(r for r in app.routes if getattr(r, "path", None) == CHAT + "/events")
    return next(
        cell.cell_contents
        for cell in events_route.endpoint.__closure__
        if hasattr(cell.cell_contents, "transport") and hasattr(cell.cell_contents, "dispatcher")
    )


async def test_p0_chat_live_session_confirm_override_stop_and_schedule(settings, monkeypatch):
    settings.data["features"]["live_enabled"] = True
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    facade = live_facade(rt)

    # Set and confirm initial Base defaults.
    facade.set_music_enabled(True, scope="persistent")
    assert facade.oc_variant() == "mature"
    assert facade.music_enabled() is True
    assert facade.interactive_rules()["turtle_soup"]["enabled"] is True

    # Verify Stage-1 flat tool budget remains <= 7.
    tools = turn_router.route_tools(rt, cards=[{"id": "t1"}])
    assert len(tools) <= 7
    direct_tool = next(t for t in tools if t["name"] == "direct_action")
    assert "configure_control" in direct_tool["parameters"]["properties"]["action"]["enum"]

    async def fake_router(**kwargs):
        tool_names = [t["name"] for t in kwargs["tools"]]
        user_payload = json.loads(kwargs["input"][-1]["content"])
        msg = user_payload["message"]
        # Stage-2 compilation call
        if tool_names == ["emit_control_batch"]:
            assert list(user_payload["schema"]["domains"]) == ["live"]
            if "8 点" in msg:
                sched_date = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
                return ResponseTurn(
                    "resp_s2_sched",
                    (
                        FunctionCall(
                            "c_s2_sched",
                            "emit_control_batch",
                            {
                                "scope": "schedule",
                                "scope_source": "inferred",
                                "schedule_ref": {
                                    "kind": "once_window",
                                    "start_local": f"{sched_date} 20:00",
                                    "end_local": f"{sched_date} 22:00",
                                    "label": "今晚 8 点直播",
                                },
                                "ops": [
                                    {"domain": "live", "target": "preset", "value": "chat_only"},
                                    {"domain": "live", "target": "scene.oc_variant", "value": "q"},
                                    {
                                        "domain": "live",
                                        "target": "schedule.create",
                                        "value": {
                                            "kind": "once_window",
                                            "start_local": f"{sched_date} 20:00",
                                            "end_local": f"{sched_date} 22:00",
                                            "label": "今晚 8 点直播",
                                        },
                                    },
                                ],
                            },
                        ),
                    ),
                    "",
                    {},
                )
            return ResponseTurn(
                "resp_s2_sess",
                (
                    FunctionCall(
                        "c_s2_sess",
                        "emit_control_batch",
                        {
                            "scope": "session",
                            "scope_source": "inferred",
                            "ops": [
                                {"domain": "live", "target": "preset", "value": "chat_only"},
                                {"domain": "live", "target": "scene.oc_variant", "value": "q"},
                                {"domain": "live", "target": "music.enabled", "value": False},
                                {"domain": "live", "target": "interactive_rules.turtle_soup.enabled", "value": False},
                                {"domain": "live", "target": "session.start", "value": True},
                            ],
                        },
                    ),
                ),
                "",
                {},
            )

        # Stage-1 routing call
        return ResponseTurn(
            "resp_s1",
            (
                FunctionCall(
                    "c_s1",
                    "direct_action",
                    {
                        "action": "configure_control",
                        "domains": ["live"],
                        "scope_hint": "auto",
                    },
                ),
            ),
            "",
            {},
        )

    monkeypatch.setattr(rt.llm, "uses_model_card", True, raising=False)
    monkeypatch.setattr(rt.llm, "capacity_window", 8192, raising=False)
    monkeypatch.setattr(rt.tasks, "responses_client", lambda: fake_router)

    operator_chat = _operator_chat_from_app(app)
    event_stream = operator_chat.transport.delivery_events()
    ready_chunk = await asyncio.wait_for(anext(event_stream), 2)
    assert "event: ready" in ready_chunk

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        # Scenario 1: Tonight's live session config + start -> T1 confirmation card -> confirm -> stop restores Base.
        req1 = str(uuid4())
        r1 = await client.post(
            CHAT,
            json={"request_id": req1, "message": "今晚直播只开 chat，换 Q 版，关掉点歌和海龟汤"},
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        card1 = body1["card"]
        assert card1["type"] == "control_confirmation"
        data1 = card1["data"]
        assert data1["scope"] == "session"
        assert data1["max_risk_tier"] == "T1"
        targets1 = {d["target"] for d in data1["diffs"]}
        assert {"scene.obs_layout", "scene.oc_variant", "music.enabled", "interactive_rules.turtle_soup.enabled", "session.start"} <= targets1
        assert facade.state() == "stopped"
        assert facade.oc_variant() == "mature"

        selected_ids = [d["op_id"] for d in data1["diffs"]]
        confirmed = await operator_chat.confirm_control_batch(req1, selected_ids)
        assert confirmed["card"]["type"] == "control_receipt"
        assert confirmed["card"]["data"]["scope"] == "session"
        assert facade.state() == "live"
        assert facade.oc_variant() == "q"
        assert facade.layout_state()["active_layout"] == "chat"
        assert facade.music_enabled() is False
        assert facade.interactive_rules()["turtle_soup"]["enabled"] is False
        assert facade.active_overrides()["active"] is True

        # SSE control_updated received on /api/v1/agent/chat/events.
        sse_chunk = await asyncio.wait_for(anext(event_stream), 2)
        assert "event: control_updated" in sse_chunk
        sse_data = json.loads(sse_chunk.split("data: ", 1)[1].strip())
        assert sse_data["action"] == "applied"
        assert "live" in sse_data["domains"]

        # Stopping the live session auto-clears session overrides and restores Base!
        await facade.control("stop")
        assert facade.state() == "stopped"
        assert facade.active_overrides()["active"] is False
        assert facade.oc_variant() == "mature"
        assert facade.music_enabled() is True
        assert facade.interactive_rules()["turtle_soup"]["enabled"] is True

        # Scenario 2: Scheduled live ("今晚 8 点直播只开 chat，用 Q 版") -> schedule with session_override.
        req2 = str(uuid4())
        r2 = await client.post(
            CHAT,
            json={"request_id": req2, "message": "今晚 8 点直播只开 chat，用 Q 版"},
        )
        assert r2.status_code == 200, r2.text
        card2 = r2.json()["card"]
        assert card2["type"] == "control_confirmation"
        assert card2["data"]["scope"] == "schedule"
        sched_ids = [d["op_id"] for d in card2["data"]["diffs"]]
        sched_confirmed = await operator_chat.confirm_control_batch(req2, sched_ids)
        assert sched_confirmed["card"]["type"] == "control_receipt"
        assert sched_confirmed["card"]["data"]["scope"] == "schedule"
        assert sched_confirmed["card"]["data"]["undoable"] is False

        schedules = facade.list_live_schedules()
        assert len(schedules) >= 1
        created = schedules[-1]
        assert created["session_override"]["scene"]["oc_variant"] == "q"
        assert created["session_override"]["scene"]["obs_layout"] == "chat"
        assert created["session_override"]["music"]["enabled"] is False

    await event_stream.aclose()


async def test_p0_t0_receipt_undo_and_t2_blocked_card(settings):
    settings.data["features"]["live_enabled"] = True
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    facade = live_facade(rt)
    operator_chat = _operator_chat_from_app(app)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        # 1. T0 immediate commit -> control_receipt + undo restores Base.
        req_t0 = str(uuid4())
        r_t0 = await client.post(
            CHAT,
            json={
                "request_id": req_t0,
                "message": "今晚临时换 Q 版",
                "intent": {"action": "configure_control", "control_domains": ["live"], "control_scope_hint": "session"},
            },
        )
        assert r_t0.status_code == 200, r_t0.text
        card_t0 = r_t0.json()["card"]
        assert card_t0["type"] == "control_receipt"
        batch_id = card_t0["data"]["batch_id"]
        assert card_t0["data"]["undoable"] is True
        assert facade.oc_variant() == "q"

        undo_res = await operator_chat.undo_control_batch(batch_id)
        assert undo_res["status"] == "undone"
        assert facade.oc_variant() == "mature"

        # Turn card reflects undone status.
        turn_res = (await client.get(f"{CHAT}/turns/{req_t0}")).raise_for_status().json()
        assert turn_res["card"]["data"]["undone"] is True
        assert turn_res["card"]["data"]["undoable"] is False

        # 2. T2-only request -> control_t2_blocked card with #settings link.
        req_t2 = str(uuid4())
        r_t2 = await client.post(
            CHAT,
            json={
                "request_id": req_t2,
                "message": "帮我改一下模型 API 密钥",
                "intent": {"action": "configure_control", "control_domains": ["system"]},
            },
        )
        assert r_t2.status_code == 200, r_t2.text
        card_t2 = r_t2.json()["card"]
        assert card_t2["type"] == "control_t2_blocked"
        assert card_t2["data"]["blocked_t2"][0]["target"] == "system.provider_credentials"
        assert card_t2["data"]["blocked_t2"][0]["settings_href"] == "#settings"
