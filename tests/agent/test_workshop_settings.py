"""ControlRegistry & ControlPlaneEngine T0/T1/T2 contract tests (replacing retired workshop_settings)."""

from __future__ import annotations

import json
from asyncio import sleep, timeout
from uuid import uuid4

import httpx
import pytest

from tuber_studio.agent.chat import router as turn_router
from tuber_studio.agent.control import (
    ControlAuditStore,
    ControlConflictError,
    ControlPlaneEngine,
    ControlRegistry,
)
from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlBatch, ControlOp


@pytest.fixture
async def workshop(settings):
    app = create_app(settings)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        yield app.state.runtime, client


async def test_control_registry_exposes_bounded_schemas_and_retires_legacy_tools(workshop):
    runtime, _ = workshop
    registry = ControlRegistry.for_runtime(runtime)
    assert {"live", "operations", "system"} <= set(registry.domains())

    live_schema = registry.domain_schema(["live"])
    assert list(live_schema["domains"]) == ["live"]
    assert "system.provider_credentials" not in json.dumps(live_schema)

    sys_schema = registry.domain_schema(["system"])
    sys_specs = {item["target"]: item for item in sys_schema["domains"]["system"]["fields"]}
    assert sys_specs["system.health"]["risk_tier"] == "T0"
    assert sys_specs["system.health"]["read_only"] is True
    assert sys_specs["system.provider_credentials"]["risk_tier"] == "T2"
    assert sys_specs["system.history_master_switch"]["risk_tier"] == "T2"

    assert not {"workshop_settings", "settings_catalog", "read_settings", "update_settings", "daily_settings", "pet_settings"} & runtime.tasks.tools.keys()
    actions = set(turn_router.direct_tool_actions())
    assert "configure_control" in actions
    assert not {"daily_settings", "pet_settings"} & actions

    tools = turn_router.route_tools(runtime)
    assert len(tools) <= 7
    direct = next(item for item in tools if item["name"] == "direct_action")
    assert set(direct["parameters"]["properties"]["domains"]["items"]["enum"]) == {
        "live",
        "operations",
        "persona",
        "system",
    }


@pytest.mark.parametrize(
    ("domain", "target", "value"),
    [
        ("live", "scene.unknown_field", "replacement"),
        ("live", "music.volume", "600"),
        ("live", "music.volume", {"url": "https://example.org/"}),
        ("operations", "browsing.interval_seconds", -5),
        ("system", "system.health", {"status": "hacked"}),
    ],
)
async def test_engine_rejects_invalid_control_ops_atomically(workshop, domain, target, value):
    runtime, _ = workshop
    registry = ControlRegistry.for_runtime(runtime)
    engine = ControlPlaneEngine(registry, ControlAuditStore(runtime.store))
    before = registry.snapshot(runtime, [domain], scope="persistent")

    batch = ControlBatch(
        scope="persistent",
        ops=[ControlOp(domain=domain, target=target, value=value)],
    )
    with pytest.raises(ValueError):
        engine.preview_batch(runtime, batch)
    assert registry.snapshot(runtime, [domain], scope="persistent") == before


async def test_engine_splits_t2_ops_without_mutating_protected_fields(workshop):
    runtime, _ = workshop
    registry = ControlRegistry.for_runtime(runtime)
    engine = ControlPlaneEngine(registry, ControlAuditStore(runtime.store))
    before_auto = runtime.browsing.policy()["top_level_auto_publish"]
    assert before_auto is False

    batch = ControlBatch(
        scope="persistent",
        ops=[
            ControlOp(op_id="op_watch", domain="operations", target="browsing.daily_watch_limit", value=13),
            ControlOp(op_id="op_t2_pub", domain="operations", target="browsing.top_level_auto_publish", value=True),
            ControlOp(op_id="op_t2_cred", domain="system", target="system.provider_credentials", value={"omni": "x"}),
        ],
    )
    preview = engine.preview_batch(runtime, batch)
    assert [op.target for op in preview.executable_ops] == ["browsing.daily_watch_limit"]
    assert {(item.target, item.settings_href) for item in preview.blocked_t2_ops} == {
        ("browsing.top_level_auto_publish", "#automation"),
        ("system.provider_credentials", "#settings"),
    }

    receipt = await engine.commit_batch(
        runtime,
        batch.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash}),
        request_id=str(uuid4()),
    )
    assert receipt.status == "applied"
    assert runtime.browsing.policy()["daily_watch_limit"] == 13
    assert runtime.browsing.policy()["top_level_auto_publish"] is False


async def test_control_plane_changes_preserve_ui_siblings_and_optimistic_scope_hash(workshop):
    runtime, client = workshop
    registry = ControlRegistry.for_runtime(runtime)
    engine = ControlPlaneEngine(registry, ControlAuditStore(runtime.store))

    limits = {"max_per_hour": 1, "max_per_day": 3}
    runtime.operations.configure(limits)
    original = runtime.operations.policy()

    batch_ops = ControlBatch(
        scope="persistent",
        ops=[
            ControlOp(domain="operations", target="browsing.daily_watch_limit", value=13),
            ControlOp(domain="operations", target="browsing.interval_seconds", value=180),
            ControlOp(domain="operations", target="illustrations.use_memes", value=True),
            ControlOp(domain="live", target="options.timezone", value="UTC"),
            ControlOp(domain="live", target="scene.background", value="transparent"),
            ControlOp(domain="live", target="music.volume", value=0.4),
        ],
    )
    preview = engine.preview_batch(runtime, batch_ops)
    await engine.commit_batch(
        runtime,
        batch_ops.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash}),
        request_id=str(uuid4()),
    )

    assert runtime.browsing.policy()["daily_watch_limit"] == 13
    assert runtime.operations.policy() == original
    (await client.put("/api/v1/operations/automation/settings", json={"max_per_hour": 4})).raise_for_status()
    assert runtime.browsing.policy()["max_per_hour"] == 4
    assert runtime.operations.account_limits() == {"max_per_hour": 4, "max_per_day": 3}
    assert (await client.get("/api/v1/live/options")).json()["timezone"] == "UTC"
    assert runtime.live.media.scene()["background"] == "transparent"
    assert (await client.get("/api/v1/live/music")).json()["settings"]["volume"] == 0.4

    # UI mutation invalidates previously observed optimistic_scope_hash.
    stale_batch = ControlBatch(
        scope="persistent",
        optimistic_scope_hash=registry.scope_hash(runtime, ["live"], scope="persistent"),
        ops=[ControlOp(domain="live", target="music.volume", value=0.5)],
    )
    data = (await client.get("/api/v1/live/music")).json()["settings"]
    (await client.put("/api/v1/live/music", json=data | {"volume": 0.25})).raise_for_status()
    with pytest.raises(ControlConflictError):
        await engine.commit_batch(runtime, stale_batch, request_id=str(uuid4()))
    assert (await client.get("/api/v1/live/music")).json()["settings"]["volume"] == 0.25


async def test_forged_settings_call_from_delegated_responses_fails_before_execution(workshop, monkeypatch):
    runtime, _ = workshop
    tasks = runtime.tasks
    registry = ControlRegistry.for_runtime(runtime)
    before = registry.snapshot(runtime, ["live"], scope="persistent")
    requests = []

    def forged(request):
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{
                "id": runtime.settings.responses_config["model"], "reasoning_efforts": ["high"],
            }]})
        payload = json.loads(request.content)
        assert payload["reasoning"] == {"effort": "high"}
        names = {tool["name"] for tool in payload["tools"]}
        assert not names.intersection({"configure_control", "pet_settings", "daily_settings", "update_settings"})
        requests.append(names)
        return httpx.Response(
            200,
            json={
                "id": "attempt",
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "name": "configure_control",
                        "call_id": "forged-call",
                        "arguments": json.dumps({"domains": ["live"], "scope_hint": "persistent"}),
                    }
                ],
            },
        )

    monkeypatch.setattr("tuber_studio.infra.inference.http_api.inference_transport", lambda _: httpx.MockTransport(forged))
    identity = str(uuid4())
    tasks.create(identity, "在后台整理一份周报，顺便改一下直播设置")
    async with timeout(5):
        while tasks.current(identity)["status"] not in {"failed", "completed", "needs_input"}:
            await sleep(0.01)
    assert requests and tasks.current(identity)["status"] == "failed"
    assert registry.snapshot(runtime, ["live"], scope="persistent") == before
