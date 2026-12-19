"""Exercise the control API and domain state without registering an operator conversation."""

import asyncio
import json
import time
from uuid import uuid4

import httpx

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import factory
from tuber_studio.app.errors import install_error_handlers
from tuber_studio.app.middleware import AuthContext
from tuber_studio.app.routes.control import register_control_routes
from tuber_studio.app.routes.operations import register_browsing_routes
from tuber_studio.app.routes.system import register_system_routes
from tuber_studio.app.routes.video_production import register_video_production_routes


async def test_headless_control_preview_confirm_cleanup_and_reverse_sync(settings, monkeypatch):
    monkeypatch.setattr(factory, "register_all_routes", lambda *args, **kwargs: None)
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", "isolated-headless-control")
    settings.admin_token = "isolated-headless-control"
    app = factory.create_app(settings, adapter=ControlledPlatform())
    state = app.state
    runtime = state.runtime
    auth = AuthContext(settings, state.auth_sessions)
    install_error_handlers(app)
    register_control_routes(app, runtime, auth.require_admin)
    register_browsing_routes(app, state.browsing, auth.require_admin, messages=state.messages)
    register_system_routes(app, settings, runtime, state.comments, state.dynamics, auth)
    register_video_production_routes(app, runtime, state.store, state.browsing, auth.require_admin)
    controls = runtime.control_service
    events = controls.updates.events()

    async def event():
        chunk = await asyncio.wait_for(anext(events), 2)
        return json.loads(chunk.split("data: ", 1)[1])

    async def stage(api, batch):
        key = str(uuid4())
        path = f"/api/v1/control/previews/{key}"
        response = await api.post(path, json=batch)
        assert response.is_success, response.text
        plan = response.json()
        return path, plan

    async def confirm(api, path, plan, **extra):
        return (await api.post(path + "/confirm", json={
            "selected_op_ids": [op["op_id"] for op in plan["executable_ops"]], **extra,
        })).raise_for_status().json()

    try:
        assert not hasattr(state, "operator_chat")
        assert not runtime.store.one("SELECT 1 FROM sqlite_master WHERE name='operator_chat_turns'")
        assert "event: ready" in await anext(events)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as api:
            unauthenticated = await api.get("/api/v1/control/catalog")
            assert unauthenticated.status_code == 401
            api.headers["Authorization"] = "Bearer " + settings.admin_token
            assert "persona" in (await api.get("/api/v1/control/catalog")).raise_for_status().json()["domains"]

            path, plan = await stage(api, {
                "scope": "persistent",
                "ops": [{"domain": "system", "target": "system.video.default_narration_speed", "value": 1.5}],
            })
            # A retry without caller-supplied op IDs retains the original preview IDs.
            repeat = (await api.post(path, json={
                "scope": "persistent", "ops": [{"domain": "system", "target": "system.video.default_narration_speed", "value": 1.5}],
            })).raise_for_status().json()
            assert repeat["executable_ops"] == plan["executable_ops"]
            receipt = await confirm(api, path, plan)
            assert receipt["status"] == "applied"
            assert (await event())["batch_id"] == receipt["batch_id"]
            # A repeated confirmation has the original receipt and no second update.
            assert (await confirm(api, path, plan))["batch_id"] == receipt["batch_id"]
            videos = "/api/v1/operations/videos"
            assert (await api.get(videos)).json()["policy"]["default_narration_speed"] == 1.5
            # An ordinary domain API write uses the same policy and broadcasts back.
            (await api.put(videos + "/policy", json={"default_narration_speed": 0.75})).raise_for_status()
            assert (await event())["action"] == "updated"
            assert controls.registry.provider("system").read_value(runtime, "system.video.default_narration_speed") == 0.75
            assert (await api.post(f"/api/v1/control/audit/{receipt['batch_id']}/undo")).status_code == 409

            batch = {"scope": "session", "ops": [{"domain": "persona", "target": "scene_mode", "value": "work"}]}
            path, plan = await stage(api, batch)
            assert plan["dual_scope"]
            assert (await api.post(path + "/confirm", json={
                "selected_op_ids": [op["op_id"] for op in plan["executable_ops"]], "scope_override": "schedule",
            })).status_code == 400
            receipt = await confirm(api, path, plan)
            assert (await event())["domains"] == ["persona"]
            restored = await api.post(f"/api/v1/control/audit/{receipt['batch_id']}/undo")
            assert restored.json()["status"] == "undone"
            assert (await event())["action"] == "undone"
            path, plan = await stage(api, batch)
            receipt = await confirm(api, path, plan)
            await event()
            (await api.delete("/api/v1/control/overrides/persona")).raise_for_status()
            assert (await event())["action"] == "cleared"
            path, plan = await stage(api, batch)
            await confirm(api, path, plan)
            await event()
            # A new session has the same effective value but is not the old grant.
            assert (await api.post(f"/api/v1/control/audit/{receipt['batch_id']}/undo")).status_code == 409
            assert controls.registry.provider("persona").read_value(runtime, "scene_mode", scope="session") == "work"
            path, plan = await stage(api, batch)
            role = runtime.character
            alternate = runtime.store.save_character(role | {"id": "scope_probe", "name": "测试角色"})
            runtime.store.activate(alternate["id"])
            runtime.store.activate(role["id"], role["version"])
            assert (await api.post(path + "/refresh")).status_code == 409
            assert (await api.post(path + "/confirm", json={
                "selected_op_ids": [op["op_id"] for op in plan["executable_ops"]],
            })).status_code == 409

            start = time.time() + 7200
            schedule = {"kind": "once_window", "start_at": start, "end_at": start + 1800}
            baseline = len(runtime.browsing.schedules.list())
            path, plan = await stage(api, {"scope": "schedule", "ops": [
                {"domain": "operations", "target": "quotas.max_per_day", "value": 20},
                {"domain": "operations", "target": "schedules.create", "value": schedule},
            ]})
            assert plan["schedule_ref"]["session_override"]["quotas"]["max_per_day"] == 20
            cancelled = await api.post(path + "/cancel")
            assert cancelled.json()["status"] == "cancelled"
            assert (await event())["action"] == "cancelled"
            assert len(runtime.browsing.schedules.list()) == baseline
            assert (await api.post(path + "/confirm", json={"selected_op_ids": []})).status_code == 409
            # Effective time fields are validated before creating the confirmation.
            invalid = schedule | {"duration_minutes": 60}
            value = {"scope": "schedule", "ops": [{"domain": "operations", "target": "schedules.create", "value": invalid}]}
            assert (await api.post(f"/api/v1/control/previews/{uuid4()}", json=value)).status_code == 400
            assert (await api.post("/api/v1/operations/automation/schedules", json=invalid)).status_code == 422
            assert len(runtime.browsing.schedules.list()) == baseline
            path, plan = await stage(api, {"scope": "schedule", "ops": [
                {"domain": "operations", "target": "schedules.create", "value": schedule},
            ]})
            confirmed = await confirm(api, path, plan)
            assert (await event())["action"] == "applied"
            schedule_id = confirmed["diffs"][0]["after"]["id"]
            assert runtime.store.one("SELECT status FROM operation_schedules WHERE id=?", (schedule_id,))["status"] == "scheduled"
            assert len(runtime.browsing.schedules.list()) == baseline + 1

        assert not runtime.store.one("SELECT 1 FROM sqlite_master WHERE name='operator_chat_turns'")
    finally:
        await events.aclose()
        runtime.store.close()
