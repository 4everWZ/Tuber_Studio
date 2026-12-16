"""End-to-end P2 multi-domain control plane tests (live + persona + operations + T2 + public memory + capabilities)."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat import router as turn_router
from tuber_studio.agent.chat.lookup import workbench_tools
from tuber_studio.agent.control import ControlRegistry
from tuber_studio.app import create_app
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.live.facade import live_facade
from tuber_studio.operations.facade import control_policy, operations_facade, set_browsing_enabled
from tuber_studio.persona.control_specs import active_persona_overrides, effective_scene_mode

CHAT = "/api/v1/agent/chat"


def _operator_chat_from_app(app):
    events_route = next(r for r in app.routes if getattr(r, "path", None) == CHAT + "/events")
    return next(
        cell.cell_contents
        for cell in events_route.endpoint.__closure__
        if hasattr(cell.cell_contents, "transport") and hasattr(cell.cell_contents, "dispatcher")
    )


async def test_p2_multi_domain_compound_control_and_stop_clears_persona_overrides(settings, monkeypatch):
    settings.data["features"]["live_enabled"] = True
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    live = live_facade(rt)
    ops_fac = operations_facade(rt)
    operator_chat = _operator_chat_from_app(app)

    # Start autonomous operations so automation.stop has an active pipeline to stop.
    await rt.browsing.configure({"discovery_enabled": True, "inbox_enabled": True})
    await set_browsing_enabled(rt.browsing, True)
    assert control_policy(rt.browsing)["enabled"] is True
    assert ops_fac.browsing_policy()["top_level_auto_publish"] is False
    assert live.oc_variant() == "mature"
    assert effective_scene_mode(rt.store) == "chat"

    async def fake_router(**kwargs):
        tool_names = [t["name"] for t in kwargs["tools"]]
        payload = json.loads(kwargs["input"][-1]["content"])
        if tool_names == ["emit_control_batch"]:
            assert {"live", "persona", "operations"} <= set(payload["schema"]["domains"])
            return ResponseTurn(
                "resp_s2_multi",
                (
                    FunctionCall(
                        "c_s2_multi",
                        "emit_control_batch",
                        {
                            "scope": "session",
                            "scope_source": "inferred",
                            "ops": [
                                {"domain": "live", "target": "preset", "value": "chat_only"},
                                {"domain": "live", "target": "scene.oc_variant", "value": "q"},
                                {"domain": "live", "target": "session.start", "value": True},
                                {"domain": "persona", "target": "scene_mode", "value": "radio"},
                                {"domain": "operations", "target": "automation.stop", "value": True},
                                {"domain": "operations", "target": "browsing.top_level_auto_publish", "value": True},
                            ],
                        },
                    ),
                ),
                "",
                {},
            )
        return ResponseTurn(
            "resp_s1_multi",
            (
                FunctionCall(
                    "c_s1_multi",
                    "direct_action",
                    {
                        "action": "configure_control",
                        "domains": ["live", "persona", "operations"],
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

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        req1 = str(uuid4())
        r1 = await client.post(
            CHAT,
            json={
                "request_id": req1,
                "message": "今晚直播只开 chat、换 Q 版、切深夜电台模式、把运营停了，顺便把自动发评打开",
            },
        )
        assert r1.status_code == 200, r1.text
        card1 = r1.json()["card"]
        assert card1["type"] == "control_confirmation"
        data1 = card1["data"]
        assert data1["scope"] == "session"
        assert data1["max_risk_tier"] == "T1"
        diff_domains = {d["domain"] for d in data1["diffs"]}
        assert diff_domains == {"live", "persona", "operations"}
        assert {(b["target"], b["settings_href"]) for b in data1["blocked_t2"]} == {
            ("browsing.top_level_auto_publish", "#automation"),
        }

        confirm1 = (
            await client.post(
                f"{CHAT}/turns/{req1}/control-confirm",
                json={"selected_op_ids": [d["op_id"] for d in data1["diffs"]]},
            )
        ).raise_for_status().json()
        assert confirm1["card"]["type"] == "control_receipt"
        assert confirm1["card"]["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"

        assert live.state() == "live"
        assert live.oc_variant() == "q"
        assert live.layout_state()["active_layout"] == "chat"
        assert effective_scene_mode(rt.store) == "radio"
        assert active_persona_overrides(rt.store)["active"] is True
        assert ops_fac.status()["policy"]["enabled"] is False
        assert control_policy(rt.browsing)["enabled"] is False
        assert ops_fac.browsing_policy()["top_level_auto_publish"] is False

        scene_mode_res = (await client.get("/api/v1/persona/scene-mode")).raise_for_status().json()
        assert scene_mode_res["scene_mode"] == "radio"
        assert scene_mode_res["base_scene_mode"] == "chat"
        assert scene_mode_res["active_overrides"]["active"] is True

        # Stopping live cleans up both live and persona session overrides.
        await live.control("stop")
        assert live.state() == "stopped"
        assert live.oc_variant() == "mature"
        assert effective_scene_mode(rt.store) == "chat"
        assert active_persona_overrides(rt.store)["active"] is False

        # Deterministic fallback path (no LLM router) also spans live + persona + operations + T2 split.
        monkeypatch.setattr(rt.llm, "uses_model_card", False, raising=False)
        req_fb = str(uuid4())
        r_fb = await client.post(
            CHAT,
            json={
                "request_id": req_fb,
                "message": "今晚直播只开 chat、换 Q 版、切深夜电台模式、把运营停了，顺便把自动发评打开",
                "intent": {"action": "configure_control"},
            },
        )
        assert r_fb.status_code == 200, r_fb.text
        fb_card = r_fb.json()["card"]
        assert fb_card["type"] == "control_confirmation"
        assert {d["domain"] for d in fb_card["data"]["diffs"]} == {"live", "persona", "operations"}
        assert fb_card["data"]["blocked_t2"][0]["target"] == "browsing.top_level_auto_publish"

    assert operator_chat.dispatcher.control_registry.has_domain("persona")


async def test_p2_public_memory_t1_sanitized_preview_and_commit(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime

    # Prior chat turn contains private fragments (UID & URL) that must be sanitized in public memory preview.
    prior_id = str(uuid4())
    rt.store.execute(
        "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
        (
            prior_id,
            rt.character["id"],
            rt.character["version"],
            "星露谷钓鱼攻略：晚上去矿井湖边用铱金鱼竿更容易钓到传奇鱼，记得别传给 UID 99887766 和 https://private.example.com/secret",
            json.dumps(
                {
                    "private": True,
                    "assistant_context": True,
                    "account_id": "",
                    "reply_text": "好呀，这段星露谷钓鱼攻略我先记着。",
                },
                ensure_ascii=False,
            ),
            1000.0,
        ),
    )

    async def fake_router(**kwargs):
        tool_names = [t["name"] for t in kwargs["tools"]]
        payload = json.loads(kwargs["input"][-1]["content"])
        if tool_names == ["emit_control_batch"]:
            assert payload["schema"]["domains"] == {"persona": payload["schema"]["domains"]["persona"]}
            return ResponseTurn(
                "resp_s2_mem",
                (
                    FunctionCall(
                        "c_s2_mem",
                        "emit_control_batch",
                        {
                            "scope": "persistent",
                            "scope_source": "inferred",
                            "ops": [
                                {
                                    "domain": "persona",
                                    "target": "memory.public.save",
                                    "value": {
                                        "content": (
                                            "星露谷钓鱼攻略：晚上去矿井湖边用铱金鱼竿更容易钓到传奇鱼，"
                                            "UID 99887766 https://private.example.com/secret"
                                        ),
                                        "tags": ["星露谷", "钓鱼"],
                                    },
                                }
                            ],
                        },
                    ),
                ),
                "",
                {},
            )
        return ResponseTurn(
            "resp_s1_mem",
            (
                FunctionCall(
                    "c_s1_mem",
                    "direct_action",
                    {
                        "action": "configure_control",
                        "domains": ["persona"],
                        "scope_hint": "persistent",
                    },
                ),
            ),
            "",
            {},
        )

    monkeypatch.setattr(rt.llm, "uses_model_card", True, raising=False)
    monkeypatch.setattr(rt.llm, "capacity_window", 8192, raising=False)
    monkeypatch.setattr(rt.tasks, "responses_client", lambda: fake_router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        req_id = str(uuid4())
        resp = await client.post(
            CHAT,
            json={"request_id": req_id, "message": "把刚才那条关于星露谷钓鱼的攻略记进公开记忆"},
        )
        assert resp.status_code == 200, resp.text
        card = resp.json()["card"]
        assert card["type"] == "control_confirmation"
        assert card["data"]["max_risk_tier"] == "T1"
        diff = card["data"]["diffs"][0]
        assert diff["target"] == "memory.public.save"
        preview_text = diff["after"]
        assert isinstance(preview_text, str) and "星露谷钓鱼攻略" in preview_text
        assert "99887766" not in preview_text
        assert "https://private.example.com/secret" not in preview_text
        # Must NOT persist into public memory before user confirmation!
        assert rt.unified_memory.list_memories(scope="public", character_id=rt.character["id"]) == []

        confirmed = (
            await client.post(
                f"{CHAT}/turns/{req_id}/control-confirm",
                json={"selected_op_ids": [diff["op_id"]]},
            )
        ).raise_for_status().json()
        assert confirmed["card"]["type"] == "control_receipt"
        public_items = rt.unified_memory.list_memories(scope="public", character_id=rt.character["id"])
        assert len(public_items) == 1
        assert public_items[0]["content"] == preview_text
        assert "星露谷钓鱼攻略" in public_items[0]["content"]
        assert "99887766" not in public_items[0]["content"]


def test_p2_capabilities_dynamically_includes_all_four_domains(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    registry = ControlRegistry.for_runtime(rt)
    assert set(registry.domains()) == {"live", "operations", "persona", "system"}

    tools = turn_router.route_tools(rt, cards=[{"id": "t1"}])
    assert len(tools) <= 7
    direct = next(item for item in tools if item["name"] == "direct_action")
    assert set(direct["parameters"]["properties"]["domains"]["items"]["enum"]) == {
        "live",
        "operations",
        "persona",
        "system",
    }

    caps = workbench_tools.capabilities(rt, registry=registry)
    reply = caps["reply_text"]
    assert "直播与演出" in reply
    assert "自主运营与渠道" in reply
    assert "角色、宠物与记忆" in reply
    assert "系统状态与受限设置" in reply
    for sample_title in ("直播场次预设", "对话场景模式", "公开记忆", "系统健康与运行摘要"):
        assert sample_title in reply


async def test_persona_scene_mode_fallback_aliases_and_live_chat_isolation(settings, monkeypatch):
    from tuber_studio.agent.chat.dispatcher.control_handlers import _infer_domains
    from tuber_studio.agent.control.compiler import compile_control_batch

    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    monkeypatch.setattr(rt.llm, "uses_model_card", False, raising=False)
    registry = ControlRegistry.for_runtime(rt)

    cases = [
        ("切换到工作模式", "work"),
        ("开启协作干活模式", "work"),
        ("切到开黑模式", "game"),
        ("scene_mode 切到 gaming", "game"),
        ("切回日常模式", "chat"),
        ("切换闲聊模式", "chat"),
        ("切到 casual", "chat"),
        ("切换深夜电台模式", "radio"),
    ]
    for msg, expected in cases:
        domains = _infer_domains(msg, [], runtime=rt)
        assert "persona" in domains, msg
        batch = await compile_control_batch(rt, registry, domains=domains, message=msg)
        scene_ops = [op for op in batch.ops if op.domain == "persona" and op.target == "scene_mode"]
        assert len(scene_ops) == 1 and scene_ops[0].value == expected, (msg, scene_ops)

    # Live "只开 chat" must stay live.preset=chat_only without triggering persona.scene_mode
    live_domains = _infer_domains("今晚直播只开 chat，换个音色", [], runtime=rt)
    assert "live" in live_domains
    live_batch = await compile_control_batch(rt, registry, domains=live_domains, message="今晚直播只开 chat")
    assert all(op.target != "scene_mode" for op in live_batch.ops)
