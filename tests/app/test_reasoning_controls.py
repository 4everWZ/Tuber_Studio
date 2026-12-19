"""Model-card constrained owner preferences across Chat and the control API."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.infra.inference import reasoning
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn

PATH = "/api/v1/control/reasoning"
CHAT = "/api/v1/agent/chat"
TARGET = "system.reasoning.chat_effort"


@pytest.fixture
async def owner(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", "isolated-reasoning")
    settings.admin_token = "isolated-reasoning"
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    levels = ["low", "medium", "high"]

    async def supported(config):
        assert config is runtime.settings
        return tuple(levels)

    monkeypatch.setattr(reasoning, "supported_efforts", supported)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as api:
            assert (await api.get(PATH)).status_code == 401
            assert (await api.patch(PATH, json={"chat_effort": "low"})).status_code == 401
            api.headers["Authorization"] = "Bearer " + settings.admin_token
            yield runtime, api, levels
    finally:
        runtime.store.close()


async def test_effort_card_atomicity_and_undo(owner):
    runtime, api, levels = owner
    controls = runtime.control_service
    events = asyncio.Queue()
    controls.updates.subscribe(events)
    defaults = {"chat_effort": "high", "subagent_effort": "high"}
    assert (await api.get(PATH)).json() == {**defaults, "available": True, "efforts": levels}
    for patch in ({}, {"other": "low"}, {"chat_effort": None}, {"chat_effort": "off"},
                  {"chat_effort": "low", "subagent_effort": "xhigh"}):
        assert (await api.patch(PATH, json=patch)).status_code in (400, 422)
    assert runtime.store.get(reasoning.PREFERENCE_KEY) is None and events.empty()

    value = {"chat_effort": "low", "subagent_effort": "medium"}
    assert (await api.patch(PATH, json=value)).raise_for_status().json() == {
        **value, "available": True, "efforts": levels,
    }
    update = events.get_nowait()["payload"]
    assert events.empty() and update["domains"] == ["system"]
    audit = controls.audit.get_batch(update["batch_id"])
    assert audit["max_risk_tier"] == "T0" and audit["scope"] == "persistent"
    assert [item["value"] for item in audit["before"]] == ["high", "high"]
    undo = f"/api/v1/control/audit/{update['batch_id']}/undo"
    levels.clear()
    assert (await api.get(PATH)).json() == {**value, "available": False, "efforts": []}
    assert (await api.patch(PATH, json={"chat_effort": "high"})).status_code == 400
    assert (await api.post(undo)).status_code == 400
    assert runtime.store.get(reasoning.PREFERENCE_KEY) == value and events.empty()
    levels.extend(["low", "medium", "high"])
    assert (await api.post(undo)).json()["status"] == "undone"
    assert events.get_nowait()["payload"]["action"] == "undone"
    assert runtime.store.get(reasoning.PREFERENCE_KEY) == defaults
    controls.updates.unsubscribe(events)


async def test_effort_restart(settings, monkeypatch):
    probes = 0

    async def supported(_config):
        nonlocal probes
        probes += 1
        return ("high", "medium")

    monkeypatch.setattr(reasoning, "supported_efforts", supported)
    for initial in (True, False):
        app = create_app(settings, adapter=ControlledPlatform())
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + settings.admin_token},
        ) as api:
            if initial:
                result = (await api.patch(PATH, json={"subagent_effort": "medium"})).raise_for_status()
                assert result.json()["efforts"] == ["high", "medium"] and probes == 1
            assert reasoning.current_efforts(app.state.store) == {"chat_effort": "high", "subagent_effort": "medium"}
            assert (await api.get(PATH)).json()["subagent_effort"] == "medium"


async def test_chat_and_settings_share_efforts_and_conflict_detection(owner, monkeypatch):
    runtime, api, levels = owner
    controls = runtime.control_service
    request = f"/api/v1/control/previews/{uuid4()}"
    op = {"domain": "system", "target": TARGET, "value": "low"}
    for scope in ("session", "schedule"):
        assert (await api.post(request, json={"scope": scope, "ops": [op]})).status_code == 400
    plan = (await api.post(request, json={"scope": "persistent", "ops": [op]})).raise_for_status().json()
    selected = {"selected_op_ids": [plan["executable_ops"][0]["op_id"]]}
    levels.remove("low")
    assert (await api.post(request + "/confirm", json=selected)).status_code == 400
    levels.append("low")
    (await api.patch(PATH, json={"chat_effort": "medium"})).raise_for_status()
    assert (await api.post(request + "/confirm", json=selected)).status_code == 409

    async def router(**kwargs):
        payload = json.loads(kwargs["input"][-1]["content"])
        if kwargs["tools"][0]["name"] == "emit_control_batch":
            fields = {spec["target"]: spec for spec in payload["schema"]["domains"]["system"]["fields"]}
            assert fields[TARGET]["risk_tier"] == "T0"
            assert not fields["system.reasoning.subagent_effort"]["read_only"]
            call = FunctionCall("write", "emit_control_batch", {"scope": "persistent", "ops": [op]})
        else:
            call = FunctionCall("route", "direct_action", {
                "action": "configure_control", "domains": ["system"],
                "mode": "read" if "多少" in payload["message"] else "write",
            })
        return ResponseTurn("local", (call,), "", {})

    monkeypatch.setattr(runtime.llm, "uses_model_card", True, raising=False)
    monkeypatch.setattr(runtime.llm, "capacity_window", 8192, raising=False)
    monkeypatch.setattr(runtime.tasks, "responses_client", lambda: router)

    async def chat(message):
        return (await api.post(CHAT, json={"request_id": str(uuid4()), "message": message})).raise_for_status().json()

    read = await chat("前台 Chat 推理强度是多少？")
    assert "medium" in read["reply_text"]
    card = (await chat("把前台 Chat 推理强度调到 low"))["card"]["data"]
    assert card["diffs"][0]["before"] == "medium"
    assert (await api.get(PATH)).json()["chat_effort"] == "low"
    (await api.patch(PATH, json={"chat_effort": "high"})).raise_for_status()
    assert (await api.post(f"/api/v1/control/audit/{card['batch_id']}/undo")).status_code == 409
    assert controls.registry.provider("system").read_value(runtime, TARGET) == "high"


async def test_effort_authority_change_during_card_check(owner, monkeypatch):
    runtime, api, _ = owner

    async def revoke(_settings):
        monkeypatch.setattr(runtime.tasks, "scope", lambda: "changed")
        return ("low", "high")

    monkeypatch.setattr(reasoning, "supported_efforts", revoke)
    assert (await api.patch(PATH, json={"chat_effort": "low"})).status_code == 409
    assert runtime.store.get(reasoning.PREFERENCE_KEY) is None
