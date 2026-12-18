"""Tests for conversational scheduling and status reporting of autonomous operations."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat.lookup import operator_facts
from tuber_studio.agent.chat.models import OperationScheduleSpec
from tuber_studio.agent.chat.router.schemas import _OPERATION_SCHEDULE_SCHEMA
from tuber_studio.app import create_app
from tuber_studio.operations.facade import OperationScheduleCreate, OperationsControlProvider
from tuber_studio.operations.kernel import schedules as schedule_kernel


def test_chat_and_control_bind_same_schedule_expiry_option():
    spec = next(item for item in OperationsControlProvider().specs() if item.target == "schedules.create")
    assert spec.model_binding == OperationScheduleCreate.__name__
    assert spec.risk_tier == "T1" and spec.allowed_scopes == ["schedule"]
    flag = OperationScheduleCreate.model_json_schema()["properties"]["stop_on_end"]
    assert flag["default"] is True
    assert spec.value_schema["properties"]["stop_on_end"] == flag
    assert _OPERATION_SCHEDULE_SCHEMA["properties"]["stop_on_end"] == flag
    for model in (OperationScheduleCreate, OperationScheduleSpec):
        with pytest.raises(ValidationError, match="stop_on_end"):
            model.model_validate({"kind": "duration", "duration_minutes": 30, "stop_on_end": "false"})


def _make_dual_router(route_fn):
    async def router_model(messages, schema, *, max_tokens):
        if schema["title"] == "TurnRoute":
            message = json.loads(messages[-1]["content"])["message"]
            return route_fn(message)
        if schema["title"] == "FrontDialogueReply":
            sys_msg = messages[-2]["content"]
            marker = "以下是本轮已经取得的读取回执："
            if marker in sys_msg:
                summary = json.loads(sys_msg.split(marker, 1)[1])["summary"]
                return {"reply_markdown": summary}
            return {"reply_markdown": "好呀。"}
        return {}

    return router_model


def test_chat_conversational_duration_window_daily_list_and_cancel(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    # Freeze clock before 20:00 so the 20:00-22:00 daily window stays scheduled rather than immediately active.
    now = operator_facts.datetime(2026, 11, 27, 15, 0, tzinfo=operator_facts.ZoneInfo("Asia/Taipei"))
    monkeypatch.setattr(operator_facts, "now", lambda _browsing: now)
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=now.timestamp))

    def route_for(message: str):
        if "看看" in message or "有哪些" in message:
            return (
                "direct_action",
                {"action": "schedule_operations", "operation_schedule": {"operation": "list"}},
            )
        if "取消" in message:
            return (
                "direct_action",
                {"action": "schedule_operations", "operation_schedule": {"operation": "cancel"}},
            )
        if "运营状态" in message:
            return ("instant_read", {"action": "operation_status"})
        if "每天" in message:
            return (
                "direct_action",
                {"action": "schedule_operations", "operation_schedule": {"operation": "create", "stop_on_end": False}},
            )
        # Simulate router picking start_operations on a timed phrase to exercise fallback promotion
        return ("direct_action", {"action": "start_operations"})

    compiled_end_options = []

    async def fake_responses_client(**kwargs):
        user_payload = json.loads(kwargs["input"][-1]["content"])
        if [tool["name"] for tool in kwargs["tools"]] == ["emit_control_batch"] and "每天" in user_payload["message"]:
            # Stage 2 supplies timing, omits the structured option and echoes a conflicting default in params.
            compiled_end_options.append(user_payload["context"]["operation_schedule"]["stop_on_end"])
            value = {"kind": "daily_window", "start_time": "20:00", "end_time": "22:00"}
            op = {"domain": "operations", "target": "schedules.create", "value": value, "params": {"stop_on_end": True}}
            return SimpleNamespace(
                calls=[SimpleNamespace(name="emit_control_batch", arguments={"scope": "schedule", "ops": [op]})],
                raw={},
            )
        tool_name, arguments = route_for(user_payload["message"])
        return SimpleNamespace(
            calls=[SimpleNamespace(name=tool_name, arguments=arguments)],
            raw={},
        )

    fake_responses_client._requires_omni_key = False
    model = _make_dual_router(lambda m: route_for(m)[1])
    monkeypatch.setattr(app.state.runtime.llm, "generate_json", model)
    monkeypatch.setattr(app.state.runtime.llm, "generate_assistant_json", model, raising=False)
    monkeypatch.setattr(
        app.state.runtime.tasks,
        "responses_client",
        lambda: fake_responses_client,
    )
    app.state.runtime.llm.uses_model_card = True

    with TestClient(app, base_url="http://127.0.0.1:8020", client=("127.0.0.1", 52000)) as client:
        path = "/api/v1/agent/chat"

        # 1. Start a 1-hour timed browsing/operations run via natural chat -> T1 confirmation -> confirm
        req1 = str(uuid4())
        r1 = client.post(
            path,
            json={"request_id": req1, "message": "让Aqua刷一个小时视频，自主运营"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["card"]["type"] == "control_confirmation"
        assert d1["card"]["data"]["scope"] == "schedule"
        assert d1["card"]["data"]["max_risk_tier"] == "T1"
        c1 = client.post(
            f"{path}/turns/{req1}/control-confirm",
            json={"selected_op_ids": [d["op_id"] for d in d1["card"]["data"]["diffs"]]},
        ).raise_for_status().json()
        assert c1["card"]["type"] == "control_receipt"
        auto1 = client.get("/api/v1/operations/automation").raise_for_status().json()
        assert auto1["policy"]["enabled"] is True
        active_sched = auto1["active_schedule"]
        assert active_sched is not None
        assert active_sched["duration_minutes"] == 60
        assert active_sched["stop_on_end"] is True
        assert "自动停止" in c1["reply_text"]

        # 2. Check operation_status includes active schedule & remaining time
        r_status = client.post(path, json={"request_id": str(uuid4()), "message": "现在自主运营状态怎么样"})
        assert r_status.status_code == 200
        assert "定时计划" in r_status.json()["reply_text"]
        assert "自动停止" in r_status.json()["reply_text"]

        schedule_path = f"/api/v1/operations/automation/schedules/{active_sched['id']}"
        client.patch(schedule_path, json={"stop_on_end": False}).raise_for_status()
        for message in ("现在自主运营状态怎么样", "看看现在有哪些定时运营计划"):
            status = client.post(path, json={"request_id": str(uuid4()), "message": message}).raise_for_status().json()
            assert "继续按基础设置运营" in status["reply_text"]
            assert "自动停止" not in status["reply_text"]
        client.patch(schedule_path, json={"stop_on_end": True}).raise_for_status()

        # 3. Configure daily schedule via natural chat -> T1 confirmation -> confirm
        req2 = str(uuid4())
        r2 = client.post(
            path,
            json={"request_id": req2, "message": "每天 20:00 到 22:00 自动刷视频，到时按基础设置继续运营"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["card"]["type"] == "control_confirmation"
        assert compiled_end_options == [False]
        assert d2["card"]["data"]["schedule_ref"]["stop_on_end"] is False
        c2 = client.post(
            f"{path}/turns/{req2}/control-confirm",
            json={"selected_op_ids": [d["op_id"] for d in d2["card"]["data"]["diffs"]]},
        ).raise_for_status().json()
        assert c2["card"]["type"] == "control_receipt"
        assert "20:00–22:00" in c2["reply_text"]
        assert "继续按基础设置运营" in c2["reply_text"]

        # 4. List scheduled operations
        r3 = client.post(path, json={"request_id": str(uuid4()), "message": "看看现在有哪些定时运营计划"})
        assert r3.status_code == 200
        assert "60 分钟" in r3.json()["reply_text"]
        assert "20:00–22:00" in r3.json()["reply_text"]
        assert "继续按基础设置运营" in r3.json()["reply_text"]

        # 5. Cancel all scheduled operations via chat (T0 direct receipt)
        r4 = client.post(path, json={"request_id": str(uuid4()), "message": "取消所有定时运营计划"})
        assert r4.status_code == 200
        assert r4.json()["card"]["type"] == "control_receipt"
        assert "已取消" in r4.json()["reply_text"]
        schedules = client.get("/api/v1/operations/automation/schedules")
        assert not any(item["status"] in {"active", "scheduled"} for item in schedules.raise_for_status().json()["items"])
        for _ in range(40):
            policy = client.get("/api/v1/operations/automation").raise_for_status().json()["policy"]
            if not policy["enabled"]:
                break
            time.sleep(0.05)
        assert policy["enabled"] is False


def test_chat_once_window_schedule_rolls_overnight_and_future_day(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    now = operator_facts.datetime(2026, 11, 27, 21, 0, tzinfo=operator_facts.ZoneInfo("Asia/Taipei"))
    monkeypatch.setattr(operator_facts, "now", lambda _browsing: now)
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=now.timestamp))

    with TestClient(app, base_url="http://127.0.0.1:8020", client=("127.0.0.1", 52000)) as client:
        path = "/api/v1/agent/chat"
        req_id = str(uuid4())
        res = client.post(
            path,
            json={
                "request_id": req_id,
                "message": "今晚 23:00 到 00:30 开自主运营，到时按基础设置继续运营",
                "intent": {
                    "action": "schedule_operations",
                    "operation_schedule": {
                        "operation": "create",
                        "kind": "once_window",
                        "start_time": "23:00",
                        "end_time": "00:30",
                        "stop_on_end": False,
                    },
                },
            },
        )
        assert res.status_code == 200
        preview_body = res.json()
        assert preview_body["card"]["type"] == "control_confirmation"
        preview = preview_body["card"]["data"]
        assert preview["schedule_ref"]["stop_on_end"] is False
        assert next(d for d in preview["diffs"] if d["target"] == "schedules.create")["after"]["stop_on_end"] is False
        confirmed = client.post(
            f"{path}/turns/{req_id}/control-confirm",
            json={"selected_op_ids": [d["op_id"] for d in preview_body["card"]["data"]["diffs"]]},
        ).raise_for_status().json()
        assert confirmed["card"]["type"] == "control_receipt"
        assert "2026-11-27 23:00" in confirmed["reply_text"]
        assert "2026-11-28 00:30" in confirmed["reply_text"]
        assert "继续按基础设置运营" in confirmed["reply_text"]
        receipt = confirmed["card"]["data"]["diffs"]
        assert next(d for d in receipt if d["target"] == "schedules.create")["after"]["stop_on_end"] is False
        items = client.get("/api/v1/operations/automation/schedules").raise_for_status().json()["items"]
        assert len(items) == 1
        assert items[0]["status"] == "scheduled"
        assert items[0]["stop_on_end"] is False
        client.patch(
            f"/api/v1/operations/automation/schedules/{items[0]['id']}", json={"label": "跨日计划"}
        ).raise_for_status()
        reread = client.get("/api/v1/operations/automation").raise_for_status().json()["schedules"][0]
        assert reread["label"] == "跨日计划"
        assert reread["stop_on_end"] is False


def test_chat_updates_http_schedule_after_confirmation_and_restart(settings, monkeypatch):
    now = operator_facts.datetime(2026, 11, 27, 12, 0, tzinfo=operator_facts.ZoneInfo("Asia/Taipei"))
    monkeypatch.setattr(operator_facts, "now", lambda _browsing: now)
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=now.timestamp))
    chat = "/api/v1/agent/chat"
    status = "/api/v1/operations/automation"
    schedules = status + "/schedules"
    connection = dict(base_url="http://127.0.0.1:8020", client=("127.0.0.1", 52000))
    with TestClient(create_app(settings, adapter=ControlledPlatform()), **connection) as client:
        row = client.post(
            schedules,
            json={"kind": "daily_window", "start_time": "21:00", "end_time": "22:00", "weekdays": [5]},
        ).raise_for_status().json()["schedule"]
        sid = row["id"]
        req = str(uuid4())
        patch = {
            "operation": "update", "schedule_id": sid, "start_time": "23:00", "end_time": "01:00",
            "weekdays": [2, 4], "timezone": "Asia/Tokyo", "stop_on_end": False, "scope_discovery": False,
            "session_override": {"quotas.max_per_hour": 0}, "closeout": {"dynamic_mode": "review"},
        }
        preview = client.post(chat, json={
            "request_id": req, "message": "调整排班，周三和周五晚间只收件",
            "intent": {"action": "schedule_operations", "operation_schedule": patch},
        }).raise_for_status().json()
        assert preview["card"]["type"] == "control_confirmation", preview["reply_text"]
        assert client.get(schedules).json()["items"] == [row]
        diffs = preview["card"]["data"]["diffs"]
        assert len(diffs) == 1 and diffs[0]["target"] == "schedules.update"
        assert diffs[0]["risk_tier"] == "T1"
        result = client.post(
            f"{chat}/turns/{req}/control-confirm", json={"selected_op_ids": [diffs[0]["op_id"]]},
        ).raise_for_status().json()
        assert result["card"]["type"] == "control_receipt"
        assert "23:00–01:00" in result["reply_text"]
        updated = client.get(status).json()["schedules"][0]
        assert updated["id"] == sid and updated["weekdays"] == [2, 4] and updated["timezone"] == "Asia/Tokyo"
        assert updated["scope_discovery"] is False and updated["scope_inbox"] is True
        assert updated["stop_on_end"] is False
        assert updated["session_override"] == {"quotas": {"max_per_hour": 0}}
        assert updated["closeout"]["dynamic_mode"] == "review"
        assert client.patch(f"{schedules}/{sid}", json={"end_time": "23:00"}).is_error
        assert client.get(schedules).json()["items"] == [updated]
        assert client.patch(f"{schedules}/{sid}", json={"enabled": False}).json()["schedule"]["status"] == "paused"

    with TestClient(create_app(settings, adapter=ControlledPlatform()), **connection) as client:
        restored = client.get(status).raise_for_status().json()
        assert restored["schedules"][0]["status"] == "paused"
        assert restored["schedules"][0]["weekdays"] == [2, 4]
        assert any(field["key"] == "quotas.max_per_hour" for field in restored["schedule_overrides"])
        result = client.post(chat, json={
            "request_id": str(uuid4()), "message": "列出当前排班",
            "intent": {"action": "schedule_operations", "operation_schedule": {"operation": "list"}},
        }).raise_for_status().json()
        assert "已暂停" in result["reply_text"] and sid in result["reply_text"]
