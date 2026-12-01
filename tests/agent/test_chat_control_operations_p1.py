"""End-to-end P1 operations & system health control plane tests."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat import router as turn_router
from tuber_studio.agent.chat.lookup import operator_facts
from tuber_studio.app import create_app
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.facade import operations_facade
from tuber_studio.operations.kernel import schedules as schedule_kernel

CHAT = "/api/v1/agent/chat"


def _operator_chat_from_app(app):
    events_route = next(r for r in app.routes if getattr(r, "path", None) == CHAT + "/events")
    return next(
        cell.cell_contents
        for cell in events_route.endpoint.__closure__
        if hasattr(cell.cell_contents, "transport") and hasattr(cell.cell_contents, "dispatcher")
    )


async def test_p1_chat_operations_schedule_stop_t2_split_and_system_health(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    rt.settings.provider_keys = {"omni": "secret-p1-key-never-leak"}
    rt.settings.data["omni"]["base_url"] = "http://192.168.50.88:8000/v1"
    rt.settings.data["omni"]["model"] = "qwen3-omni-30b"
    rt.settings.data["omni"]["responses_model"] = "qwen3-27b-bg"
    rt.gateway_diagnostics = {"connected": True, "foreground_available": True, "background_available": True, "latency_ms": 18.5}

    facade = operations_facade(rt)
    operator_chat = _operator_chat_from_app(app)
    registry = operator_chat.dispatcher.control_registry
    assert registry.has_domain("operations")
    assert registry.has_domain("system")

    # Verify Stage-1 schema exposes operations in configure_control domains and stays <= 7 tools.
    tools = turn_router.route_tools(rt, cards=[{"id": "t1"}])
    assert len(tools) <= 7
    direct_tool = next(t for t in tools if t["name"] == "direct_action")
    assert "operations" in direct_tool["parameters"]["properties"]["domains"]["items"]["enum"]

    # Exercise a runner UTC date that still differs from the business date.
    utc_now = datetime(2026, 11, 29, 16, 30, tzinfo=UTC)
    local_now = utc_now.astimezone(ZoneInfo(facade.operation_timezone()))
    monkeypatch.setattr(operator_facts, "now", lambda _browsing: local_now)
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=utc_now.timestamp))
    today = local_now.date().isoformat()
    tomorrow = (local_now.date() + timedelta(days=1)).isoformat()

    async def fake_router(**kwargs):
        tool_names = [t["name"] for t in kwargs["tools"]]
        payload = json.loads(kwargs["input"][-1]["content"])
        msg = payload["message"]

        if tool_names == ["emit_control_batch"]:
            if "10 点到 12 点" in msg:
                assert "operations" in payload["schema"]["domains"]
                assert "live" not in payload["schema"]["domains"]
                ops = [
                    {"domain": "operations", "target": "pipelines.inbox_enabled", "value": True},
                    {"domain": "operations", "target": "pipelines.discovery_enabled", "value": False},
                    {"domain": "operations", "target": "quotas.max_per_hour", "value": 3},
                    {
                        "domain": "operations",
                        "target": "schedules.create",
                        "value": {
                            "kind": "once_window",
                            "start_local": f"{today} 22:00",
                            "end_local": f"{tomorrow} 00:00",
                            "scope_discovery": False,
                            "scope_inbox": True,
                            "label": "今晚 10 点到 12 点仅开 Inbox",
                        },
                    },
                ]
                if "自动发评" in msg:
                    ops.append({"domain": "operations", "target": "browsing.top_level_auto_publish", "value": True})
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
                                    "start_local": f"{today} 22:00",
                                    "end_local": f"{tomorrow} 00:00",
                                    "scope_discovery": False,
                                    "scope_inbox": True,
                                    "label": "今晚 10 点到 12 点仅开 Inbox",
                                },
                                "ops": ops,
                            },
                        ),
                    ),
                    "",
                    {},
                )
            if "自动发评" in msg:
                return ResponseTurn(
                    "resp_s2_t2",
                    (
                        FunctionCall(
                            "c_s2_t2",
                            "emit_control_batch",
                            {
                                "scope": "persistent",
                                "scope_source": "inferred",
                                "ops": [
                                    {"domain": "operations", "target": "browsing.top_level_auto_publish", "value": True}
                                ],
                            },
                        ),
                    ),
                    "",
                    {},
                )
            if "运营停了" in msg:
                return ResponseTurn(
                    "resp_s2_stop",
                    (
                        FunctionCall(
                            "c_s2_stop",
                            "emit_control_batch",
                            {
                                "scope": "session",
                                "scope_source": "inferred",
                                "ops": [{"domain": "operations", "target": "automation.stop", "value": True}],
                            },
                        ),
                    ),
                    "",
                    {},
                )
            return ResponseTurn(
                "resp_s2_health",
                (
                    FunctionCall(
                        "c_s2_health",
                        "emit_control_batch",
                        {
                            "scope": "session",
                            "scope_source": "inferred",
                            "ops": [{"domain": "system", "target": "system.health", "value": None}],
                        },
                    ),
                ),
                "",
                {},
            )

        # Stage-1 routing
        if "网关" in msg or "健康度" in msg:
            domains = ["system"]
        else:
            domains = ["operations"]
        return ResponseTurn(
            "resp_s1",
            (
                FunctionCall(
                    "c_s1",
                    "direct_action",
                    {"action": "configure_control", "domains": domains, "scope_hint": "auto"},
                ),
            ),
            "",
            {},
        )

    monkeypatch.setattr(rt.llm, "uses_model_card", True, raising=False)
    monkeypatch.setattr(rt.llm, "capacity_window", 8192, raising=False)
    monkeypatch.setattr(rt.tasks, "responses_client", lambda: fake_router)

    event_stream = operator_chat.transport.delivery_events()
    ready_chunk = await asyncio.wait_for(anext(event_stream), 2)
    assert "event: ready" in ready_chunk

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        # 1. Schedule with pipeline + quota overrides -> T1 confirmation -> confirm -> schedule persisted with session_override
        req1 = str(uuid4())
        r1 = await client.post(
            CHAT,
            json={
                "request_id": req1,
                "message": "今晚 10 点到 12 点只开 inbox 回私信，不开主动刷视频，每小时最多发 3 条",
            },
        )
        assert r1.status_code == 200, r1.text
        card1 = r1.json()["card"]
        assert card1["type"] == "control_confirmation"
        assert card1["data"]["scope"] == "schedule"
        assert card1["data"]["max_risk_tier"] == "T1"
        targets1 = {d["target"] for d in card1["data"]["diffs"]}
        assert {
            "pipelines.inbox_enabled",
            "pipelines.discovery_enabled",
            "quotas.max_per_hour",
            "schedules.create",
        } <= targets1

        confirm1 = (
            await client.post(
                f"{CHAT}/turns/{req1}/control-confirm",
                json={"selected_op_ids": [d["op_id"] for d in card1["data"]["diffs"]]},
            )
        ).raise_for_status().json()
        assert confirm1["card"]["type"] == "control_receipt"
        assert confirm1["card"]["data"]["scope"] == "schedule"
        assert confirm1["card"]["data"]["undoable"] is False

        sse_chunk = await asyncio.wait_for(anext(event_stream), 2)
        assert "event: control_updated" in sse_chunk

        schedules = facade.list_schedules()
        assert len(schedules) >= 1
        created_sched = schedules[-1]
        assert created_sched["scope_inbox"] is True
        assert created_sched["scope_discovery"] is False
        assert created_sched["session_override"]["pipelines"]["inbox_enabled"] is True
        assert created_sched["session_override"]["pipelines"]["discovery_enabled"] is False
        assert created_sched["session_override"]["quotas"]["max_per_hour"] == 3

        # 2. T0 stop operations -> direct control_receipt
        req2 = str(uuid4())
        r2 = await client.post(CHAT, json={"request_id": req2, "message": "把运营停了"})
        assert r2.status_code == 200, r2.text
        card2 = r2.json()["card"]
        assert card2["type"] == "control_receipt"
        assert card2["data"]["max_risk_tier"] == "T0"
        assert any(d["target"] == "automation.stop" for d in card2["data"]["diffs"])

        # 3a. T2 alone ("顺便把自动发评打开") -> control_t2_blocked with #automation link, never mutating Base
        assert facade.browsing_policy()["top_level_auto_publish"] is False
        req3 = str(uuid4())
        r3 = await client.post(CHAT, json={"request_id": req3, "message": "顺便把自动发评打开"})
        assert r3.status_code == 200, r3.text
        card3 = r3.json()["card"]
        assert card3["type"] == "control_t2_blocked"
        assert card3["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"
        assert card3["data"]["blocked_t2"][0]["settings_href"] == "#automation"
        assert facade.browsing_policy()["top_level_auto_publish"] is False

        # 3b. Mixed batch (safe schedule + T2 auto_publish) -> T1 confirmation splits T2 out cleanly
        req4 = str(uuid4())
        r4 = await client.post(
            CHAT,
            json={
                "request_id": req4,
                "message": "今晚 10 点到 12 点只开 inbox 回私信，不开主动刷视频，每小时最多发 3 条，顺便把自动发评打开",
            },
        )
        assert r4.status_code == 200, r4.text
        card4 = r4.json()["card"]
        assert card4["type"] == "control_confirmation"
        assert card4["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"
        assert card4["data"]["blocked_t2"][0]["settings_href"] == "#automation"
        confirm4 = (
            await client.post(
                f"{CHAT}/turns/{req4}/control-confirm",
                json={"selected_op_ids": [d["op_id"] for d in card4["data"]["diffs"]]},
            )
        ).raise_for_status().json()
        assert confirm4["card"]["type"] == "control_receipt"
        assert confirm4["card"]["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"
        assert facade.browsing_policy()["top_level_auto_publish"] is False

        # 4. System health query ("查一下 27B 网关和当前配额健康度") -> sanitized snapshot
        req5 = str(uuid4())
        r5 = await client.post(CHAT, json={"request_id": req5, "message": "查一下 27B 网关和当前配额健康度"})
        assert r5.status_code == 200, r5.text
        body5 = r5.json()
        assert body5["card"]["type"] == "control_receipt"
        health = body5["card"]["data"]["diffs"][0]["after"]
        wire = json.dumps(body5, ensure_ascii=False)
        assert "secret-p1-key-never-leak" not in wire
        assert "192.168.50.88" not in wire
        assert health["model"]["active_model"] == "qwen3-omni-30b"
        assert health["model"]["background_model"] == "qwen3-27b-bg"
        assert health["gateway"]["connected"] is True
        assert health["gateway"]["latency_ms"] == 18.5
        assert "max_per_hour" in health["operations"]["quotas"]
        assert "used_per_hour" in health["operations"]["quotas"]
        assert "direct_quota_reserve" in health["operations"]["quotas"]
        assert "visibility_risk" in health["operations"]
        assert "schedules" in health

        # 5. Deterministic fallback (no LLM router) also works for operations + T2 + system.health
        monkeypatch.setattr(rt.llm, "uses_model_card", False, raising=False)
        req_fb = str(uuid4())
        r_fb = await client.post(
            CHAT,
            json={
                "request_id": req_fb,
                "message": "今晚 10 点到 12 点只开 inbox 回私信，不开主动刷视频，每小时最多发 3 条，顺便把自动发评打开",
                "intent": {"action": "configure_control", "control_domains": ["operations"]},
            },
        )
        assert r_fb.status_code == 200, r_fb.text
        fb_card = r_fb.json()["card"]
        assert fb_card["type"] == "control_confirmation"
        assert fb_card["data"]["scope"] == "schedule"
        assert {d["target"] for d in fb_card["data"]["diffs"]} >= {
            "pipelines.inbox_enabled",
            "pipelines.discovery_enabled",
            "quotas.max_per_hour",
            "schedules.create",
        }
        assert fb_card["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"

        # 6. Session override via T0 quota change + /control/overrides + /operations/automation + DELETE override
        req_q = str(uuid4())
        r_q = await client.post(
            CHAT,
            json={
                "request_id": req_q,
                "message": "今晚临时每小时最多发 3 条",
                "intent": {"action": "configure_control", "control_domains": ["operations"], "control_scope_hint": "session"},
            },
        )
        assert r_q.status_code == 200, r_q.text
        assert r_q.json()["card"]["type"] == "control_receipt"
        ov_res = (await client.get("/api/v1/control/overrides")).raise_for_status().json()
        assert ov_res["overrides"]["operations"]["active"] is True
        auto_now = (await client.get("/api/v1/operations/automation")).raise_for_status().json()
        assert auto_now["active_overrides"]["active"] is True
        assert auto_now["policy"]["max_per_hour"] == 3
        del_res = (await client.delete("/api/v1/control/overrides/operations")).raise_for_status().json()
        assert del_res["cleared"] is True
        auto_after = (await client.get("/api/v1/operations/automation")).raise_for_status().json()
        assert auto_after["active_overrides"]["active"] is False

    await event_stream.aclose()


async def test_p0_control_cancel_idempotency_inactive_master_pipeline_and_health_read_mode(
    settings, monkeypatch
):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    rt.settings.provider_keys = {"omni": "secret-read-mode-key"}
    rt.settings.data["omni"]["base_url"] = "http://192.168.50.99:8000/v1"
    rt.settings.data["omni"]["model"] = "qwen3-omni-30b"
    rt.settings.data["omni"]["responses_model"] = "qwen3-27b-bg"
    rt.gateway_diagnostics = {"connected": True, "latency_ms": 12.0}

    facade = operations_facade(rt)
    operator_chat = _operator_chat_from_app(app)
    audit = operator_chat.dispatcher.control_audit

    # Configure inbox_enabled=True while master switch automation.enabled remains False.
    await rt.browsing.configure({"inbox_enabled": True, "discovery_enabled": False}, scope="persistent")
    assert facade.status()["policy"]["enabled"] is False

    utc_now = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    local_now = utc_now.astimezone(ZoneInfo(facade.operation_timezone()))
    monkeypatch.setattr(operator_facts, "now", lambda _browsing: local_now)
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=utc_now.timestamp))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        # 1. Inactive master switch clarifies pipeline diff instead of misleading True -> True.
        req_cancel = str(uuid4())
        r_sched = await client.post(
            CHAT,
            json={
                "request_id": req_cancel,
                "message": "今晚10点到11点只开私信，不要开主动刷视频",
                "intent": {"action": "configure_control", "control_domains": ["operations"]},
            },
        )
        assert r_sched.status_code == 200, r_sched.text
        card = r_sched.json()["card"]
        assert card["type"] == "control_confirmation"
        inbox_diff = next(d for d in card["data"]["diffs"] if d["target"] == "pipelines.inbox_enabled")
        assert inbox_diff["before"] != True  # noqa: E712 — must not render misleading 开启 -> 开启
        assert "总开关" in str(inbox_diff["before"])
        assert any("自主运营总开关处于关闭状态" in w for w in card["data"]["warnings"])
        assert audit.get_pending_preview(req_cancel) is not None

        # 2. Cancel pending confirmation: clears pending preview, creates no schedules/overrides, is idempotent.
        cancel_res = (await client.post(f"{CHAT}/turns/{req_cancel}/control-cancel")).raise_for_status().json()
        assert cancel_res["card"]["type"] == "control_confirmation"
        assert cancel_res["card"]["data"]["status"] == "cancelled"
        assert cancel_res["card"]["data"]["message"] == "已取消本次控制调整。"
        assert audit.get_pending_preview(req_cancel) is None
        assert facade.list_schedules() == []
        assert facade.active_overrides()["active"] is False

        # Repeat cancel is idempotent.
        cancel_again = (await client.post(f"{CHAT}/turns/{req_cancel}/control-cancel")).raise_for_status().json()
        assert cancel_again["card"]["data"]["status"] == "cancelled"

        # Confirming or refreshing a cancelled turn is rejected with 409.
        confirm_after_cancel = await client.post(
            f"{CHAT}/turns/{req_cancel}/control-confirm",
            json={"selected_op_ids": [d["op_id"] for d in card["data"]["diffs"]]},
        )
        assert confirm_after_cancel.status_code == 409
        refresh_after_cancel = await client.post(f"{CHAT}/turns/{req_cancel}/refresh-confirmation")
        assert refresh_after_cancel.status_code == 409

        # Persisted turn reflects cancelled state.
        persisted = (await client.get(f"{CHAT}/turns/{req_cancel}")).raise_for_status().json()
        assert persisted["card"]["data"]["status"] == "cancelled"

        # 3. Read mode with ["system", "operations"] must format health summary + control_receipt, never str(dict).
        req_health = str(uuid4())
        r_health = await client.post(
            CHAT,
            json={
                "request_id": req_health,
                "message": "查一下当前系统状态、网关连通和运营配额健康度",
                "intent": {
                    "action": "configure_control",
                    "control_domains": ["system", "operations"],
                    "control_mode": "read",
                },
            },
        )
        assert r_health.status_code == 200, r_health.text
        health_body = r_health.json()
        assert "{'status'" not in health_body["reply_text"]
        assert "当前系统与配额健康摘要" in health_body["reply_text"]
        assert "网关：正常" in health_body["reply_text"]
        assert health_body["card"]["type"] == "control_receipt"
        assert health_body["card"]["data"]["undoable"] is False
        assert health_body["card"]["data"]["diffs"][0]["target"] == "system.health"
        wire = json.dumps(health_body, ensure_ascii=False)
        assert "secret-read-mode-key" not in wire
        assert "192.168.50.99" not in wire

        # Cancelling an already-executed control_receipt fails cleanly with 409.
        cancel_receipt = await client.post(f"{CHAT}/turns/{req_health}/control-cancel")
        assert cancel_receipt.status_code == 409
