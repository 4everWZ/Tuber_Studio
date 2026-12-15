"""Tests for L4 embodiment REST API, private-chat on-demand mirror, visual self-anchor, and T0 control plane."""

from __future__ import annotations

import io
import json
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image

from tuber_studio.agent.chat import OperatorChat
from tuber_studio.agent.chat import router as turn_router
from tuber_studio.agent.chat.l2_bridge import build_owner_chat_context
from tuber_studio.agent.chat.models import _DIRECT_READS, _PRESENTED_READS, ChatIntent, ChatTurn
from tuber_studio.agent.control import ControlAuditStore, ControlPlaneEngine, ControlRegistry
from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.persona.characters.embodiment import (
    save_visual_self_anchor_enabled,
    visual_self_anchor_enabled,
)
from tuber_studio.persona.control_specs import effective_embodiment_state


def _png_bytes(color: tuple[int, int, int] = (30, 120, 220), size: tuple[int, int] = (24, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _install_fake_text_provider(runtime, calls: list[list[dict]], reply: str = "今天穿着深蓝女仆装哟～") -> None:
    class FakeChatProvider:
        uses_model_card = False
        config = {"max_tokens": 1024}
        last_usage = {"prompt_tokens": 20, "completion_tokens": 8}

        async def close(self):
            return None

        async def generate_text_stream(self, messages, *, max_tokens, on_content=None, on_stage=None, **kwargs):
            calls.append(messages)
            if on_stage:
                on_stage("generating")
            if on_content:
                on_content(reply)
            return reply

    runtime.chat_llm = FakeChatProvider()


def test_embodiment_rest_endpoints_and_operations_auth_preserved(settings):
    app = create_app(settings)
    auth = {"Authorization": "Bearer " + settings.admin_token}
    png = _png_bytes()

    with TestClient(app) as client:
        # Requires admin auth
        assert client.get("/api/v1/persona/embodiment/settings").status_code == 401
        assert client.get("/api/v1/persona/embodiment/whale").status_code == 401

        # /settings must be routed before /{character_id}
        res = client.get("/api/v1/persona/embodiment/settings", headers=auth)
        assert res.status_code == 200
        assert res.json() == {"enabled": True}

        res = client.put("/api/v1/persona/embodiment/settings", headers=auth, json={"enabled": False})
        assert res.status_code == 200
        assert res.json() == {"enabled": False}
        assert client.get("/api/v1/persona/embodiment/settings", headers=auth).json() == {"enabled": False}
        client.put("/api/v1/persona/embodiment/settings", headers=auth, json={"enabled": True}).raise_for_status()

        # Enable operations authorization & record baseline character version
        op_before = app.state.runtime.operations.configure(
            {"enabled": True}, account_id="1001", character=app.state.runtime.character
        )
        version_before = app.state.runtime.character["version"]
        char_before = client.get("/api/v1/persona/characters/whale", headers=auth).raise_for_status().json()

        # Initial embodiment state
        state = client.get("/api/v1/persona/embodiment/whale", headers=auth).raise_for_status().json()
        assert state["character_id"] == "whale"
        assert state["active_form"] == "q"
        assert state["active_outfit_id"] == "default_q_maid"
        assert state["visual_self_anchor_enabled"] is True
        assert len(state["outfits"]) >= 2

        # Switch form via PATCH without touching character card version or operations policy
        switched = (
            client.patch("/api/v1/persona/embodiment/whale/state", headers=auth, json={"active_form": "mature"})
            .raise_for_status()
            .json()
        )
        assert switched["active_form"] == "mature"
        assert switched["active_outfit_id"] == "default_mature_outfit"

        char_after = client.get("/api/v1/persona/characters/whale", headers=auth).raise_for_status().json()
        assert char_after == char_before
        assert app.state.runtime.character["version"] == version_before
        app.state.runtime.operations.assert_authorized(
            automatic=True,
            channel="top_level",
            account_id="1001",
            character=app.state.runtime.character,
            epoch=op_before["epoch"],
        )

        # Create custom outfit -> returns full EmbodimentStateResponse
        created = (
            client.post(
                "/api/v1/persona/embodiment/whale/outfits",
                headers=auth,
                json={
                    "outfit_id": "winter_coat",
                    "name": "冬日大衣",
                    "form_variant": "both",
                    "description": "米白色毛呢大衣配深蓝围巾。",
                    "visual_guidance": "Warm winter wool coat with navy scarf.",
                },
            )
            .raise_for_status()
            .json()
        )
        assert any(o["outfit_id"] == "winter_coat" for o in created["outfits"])

        # Update custom outfit -> returns full EmbodimentStateResponse
        updated = (
            client.put(
                "/api/v1/persona/embodiment/whale/outfits/winter_coat",
                headers=auth,
                json={"name": "冬日羊绒大衣"},
            )
            .raise_for_status()
            .json()
        )
        coat = next(o for o in updated["outfits"] if o["outfit_id"] == "winter_coat")
        assert coat["name"] == "冬日羊绒大衣"

        # Upload wardrobe reference -> returns full EmbodimentStateResponse
        uploaded = (
            client.put(
                "/api/v1/persona/embodiment/whale/outfits/winter_coat/reference",
                headers=auth | {"Content-Type": "image/png"},
                content=png,
            )
            .raise_for_status()
            .json()
        )
        coat_up = next(o for o in uploaded["outfits"] if o["outfit_id"] == "winter_coat")
        assert coat_up["reference_available"] is True
        assert coat_up["reference_source"] == "wardrobe"
        sha = coat_up["reference_sha256"]
        assert sha

        # Read full image & thumbnail
        ref_res = client.get(
            f"/api/v1/persona/embodiment/whale/outfits/winter_coat/reference?sha256={sha}",
            headers=auth,
        )
        assert ref_res.status_code == 200
        assert ref_res.headers["content-type"].startswith("image/png")
        assert ref_res.content == png

        thumb_res = client.get(
            f"/api/v1/persona/embodiment/whale/outfits/winter_coat/reference?sha256={sha}&thumbnail=true",
            headers=auth,
        )
        assert thumb_res.status_code == 200
        assert thumb_res.headers["content-type"].startswith("image/png")

        # Missing reference on generic OC returns 404
        oc = client.post("/api/v1/persona/characters", headers=auth, json={"name": "测试角色"}).raise_for_status().json()
        missing_ref = client.get(
            f"/api/v1/persona/embodiment/{oc['id']}/outfits/default_outfit/reference",
            headers=auth,
        )
        assert missing_ref.status_code == 404

        # Clear wardrobe reference
        cleared = (
            client.delete("/api/v1/persona/embodiment/whale/outfits/winter_coat/reference", headers=auth)
            .raise_for_status()
            .json()
        )
        coat_cleared = next(o for o in cleared["outfits"] if o["outfit_id"] == "winter_coat")
        assert coat_cleared["reference_source"] != "wardrobe"

        # Delete custom outfit (builtin forbidden)
        assert (
            client.delete("/api/v1/persona/embodiment/whale/outfits/default_q_maid", headers=auth).status_code == 400
        )

        deleted = (
            client.delete("/api/v1/persona/embodiment/whale/outfits/winter_coat", headers=auth)
            .raise_for_status()
            .json()
        )
        assert not any(o["outfit_id"] == "winter_coat" for o in deleted["outfits"])


async def test_private_chat_mirror_read_dispatch_with_and_without_image(settings):
    app = create_app(settings)
    rt = app.state.runtime
    await rt.open()
    try:
        assert "inspect_self_appearance" in _DIRECT_READS
        assert "inspect_self_appearance" in _PRESENTED_READS
        assert "inspect_self_appearance" in turn_router.direct_tool_actions()
        tools = turn_router.route_tools(rt)
        instant_read = next(t for t in tools if t["name"] == "instant_read")
        assert "inspect_self_appearance" in instant_read["parameters"]["properties"]["action"]["enum"]

        # 1) With image reference available (anchor OFF so we isolate per-turn mirror injection)
        save_visual_self_anchor_enabled(rt.store, False)
        rt.embodiment.set_outfit_reference("whale", "default_q_maid", _png_bytes((20, 90, 200), (600, 400)))
        calls: list[list[dict]] = []
        _install_fake_text_provider(rt, calls, reply="今天穿的是深蓝女仆装，配了白色鲸鱼围裙。")

        chat = OperatorChat(rt, rt.store, rt.browsing, app.state.dynamics)
        res = await chat.send(
            ChatTurn(
                request_id=uuid4(),
                message="你今天穿的什么？照下镜子给我看看。",
                intent=ChatIntent(action="inspect_self_appearance"),
            )
        )
        assert "深蓝女仆装" in res["reply_text"]
        assert res["tool_receipt"]["group"] == "embodiment"
        assert res["tool_receipt"]["values"]["active_form"] == "q"
        assert res["tool_receipt"]["values"]["active_outfit"]["outfit_id"] == "default_q_maid"
        assert res["tool_receipt"]["values"]["has_visual_image"] is True
        assert "data:image/" not in json.dumps(res, ensure_ascii=False)

        # Front dialogue received the 512px image_url block for THIS turn only
        assert len(calls) == 1
        user_msg = calls[0][-1]
        assert isinstance(user_msg["content"], list)
        img_parts = [p for p in user_msg["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(img_parts) == 1
        assert img_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")

        # Next ordinary chat turn does NOT carry mirror image (visual anchor is OFF)
        calls.clear()
        await chat.send(
            ChatTurn(
                request_id=uuid4(),
                message="刚才聊到哪儿啦？",
                intent=ChatIntent(action="chat"),
            )
        )
        assert len(calls) == 1
        assert not any(
            isinstance(msg.get("content"), list)
            and any(p.get("type") == "image_url" for p in msg["content"] if isinstance(p, dict))
            for msg in calls[0]
        )

        # 2) Without any reference image (e.g. generic OC with no uploaded reference)
        oc = rt.store.save_character(
            {
                "id": "oc-mirror-noimg",
                "name": "无图测试角色",
                "core": {"appearance": {"hair": "银色短发"}},
                "style": {},
                "voice_profile": rt.settings.default_character_voice(),
                "avatar_manifest": rt.character["avatar_manifest"],
            }
        )
        await rt.activate(oc["id"])
        calls.clear()
        res_noimg = await chat.send(
            ChatTurn(
                request_id=uuid4(),
                message="衣橱里有什么衣服？",
                intent=ChatIntent(action="inspect_self_appearance"),
            )
        )
        assert res_noimg["tool_receipt"]["group"] == "embodiment"
        assert res_noimg["tool_receipt"]["values"]["has_visual_image"] is False
        assert len(calls) == 1
        assert isinstance(calls[0][-1]["content"], str)
    finally:
        await rt.close()


async def test_visual_self_anchor_slot_off_on_and_temporary_isolation(settings):
    app = create_app(settings)
    rt = app.state.runtime
    await rt.open()
    try:
        rt.embodiment.set_outfit_reference("whale", "default_q_maid", _png_bytes((15, 70, 180), (400, 400)))
        calls: list[list[dict]] = []
        _install_fake_text_provider(rt, calls, reply="在呢，这就陪你聊。")
        chat = OperatorChat(rt, rt.store, rt.browsing, app.state.dynamics)

        def count_images(messages: list[dict]) -> int:
            return sum(
                1
                for msg in messages
                if isinstance(msg.get("content"), list)
                for part in msg["content"]
                if isinstance(part, dict) and part.get("type") == "image_url"
            )

        # Default ON (M2) -> visual anchor injected into non-temporary owner chat
        assert visual_self_anchor_enabled(rt.store) is True
        await chat.send(ChatTurn(request_id=uuid4(), message="早安", intent=ChatIntent(action="chat")))
        assert count_images(calls[-1]) == 1

        # Turn OFF -> zero visual blocks
        save_visual_self_anchor_enabled(rt.store, False)
        await chat.send(ChatTurn(request_id=uuid4(), message="中午好呀", intent=ChatIntent(action="chat")))
        assert count_images(calls[-1]) == 0

        # Turn back ON -> visual anchor injected again
        save_visual_self_anchor_enabled(rt.store, True)
        await chat.send(ChatTurn(request_id=uuid4(), message="下午好呀", intent=ChatIntent(action="chat")))
        assert count_images(calls[-1]) == 1

        # Temporary chat -> zero visual blocks even when ON
        await chat.send(
            ChatTurn(request_id=uuid4(), message="临时问一句", temporary=True, intent=ChatIntent(action="chat"))
        )
        assert count_images(calls[-1]) == 0

        # Direct l2_bridge.build_owner_chat_context forwards visual_anchor_blocks into base node
        anchor = rt.embodiment.build_visual_anchor_block("whale")
        assert len(anchor) == 2
        built = build_owner_chat_context(
            rt.character,
            {"event_id": "op:1", "text": "你好", "is_operator": True},
            visual_anchor_blocks=anchor,
        )
        assert count_images(built) == 1
    finally:
        await rt.close()


async def test_t0_control_plane_embodiment_switches_without_card_version_bump(runtime):
    registry = ControlRegistry.for_runtime(runtime)
    engine = ControlPlaneEngine(registry, ControlAuditStore(runtime.store))
    before_version = runtime.character["version"]

    # Persistent T0 switch
    receipt_persist = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            scope_source="explicit",
            ops=[ControlOp(domain="persona", target="embodiment.active_form", value="mature")],
        ),
        request_id=str(uuid4()),
    )
    assert receipt_persist.status == "applied"
    assert receipt_persist.max_risk_tier == "T0"
    assert runtime.embodiment.get_state("whale")["active_form"] == "mature"
    assert runtime.character["version"] == before_version

    # Create a custom outfit compatible with q, then switch outfit in session scope
    runtime.embodiment.create_outfit(
        "whale",
        {"outfit_id": "casual_hoodie", "name": "连帽卫衣", "form_variant": "both", "description": "浅蓝连帽卫衣。"},
    )
    receipt_session = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="session",
            scope_source="explicit",
            ops=[
                ControlOp(domain="persona", target="embodiment.active_form", value="q"),
                ControlOp(domain="persona", target="embodiment.active_outfit_id", value="casual_hoodie"),
            ],
        ),
        request_id=str(uuid4()),
    )
    assert receipt_session.status == "applied"
    assert receipt_session.max_risk_tier == "T0"
    eff = effective_embodiment_state(
        runtime.store, settings=runtime.settings, character_id="whale", embodiment=runtime.embodiment
    )
    assert eff is not None
    assert eff["active_form"] == "q"
    assert eff["active_outfit_id"] == "casual_hoodie"
    # Base persistent state remains mature
    assert runtime.embodiment.get_state("whale")["active_form"] == "mature"
    assert runtime.character["version"] == before_version
