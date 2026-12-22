"""Tests for the read-only mirror tool (`inspect_self_appearance`), multimodal Responses input, and image embodiment pinning."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from types import SimpleNamespace

import httpx
from PIL import Image

from tests.support.operations_helpers import BV  # noqa: F401
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.config import Settings
from tuber_studio.infra.inference.responses_provider import ResponsesClient, ResponseTurn
from tuber_studio.operations.channels.attachments import images as ops_images
from tuber_studio.operations.kernel.l2_bridge import (
    EmbodimentService as BridgedEmbodimentService,
)
from tuber_studio.operations.kernel.l2_bridge import (
    build_base_node,
    create_context_tree,
    fork_top_level_comment_branch,
    render_openai_messages,
    to_responses_input,
)
from tuber_studio.operations.kernel.session import run_tool_session
from tuber_studio.operations.kernel.tools import (
    ALL_OPERATION_TOOL_NAMES,
    OperationToolSession,
    operation_tool_definitions,
)
from tuber_studio.persona.assets.workstation_images import ImageBrief
from tuber_studio.persona.characters import references as char_references
from tuber_studio.persona.characters.embodiment import EmbodimentService


def _png_bytes(color: str = "royalblue", size: tuple[int, int] = (128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_inspect_self_appearance_schema_and_read_only_tools():
    assert BridgedEmbodimentService is EmbodimentService
    assert "inspect_self_appearance" in ALL_OPERATION_TOOL_NAMES

    resp_tools = {t["name"]: t for t in operation_tool_definitions(format="responses")}
    assert "inspect_self_appearance" in resp_tools
    mirror_def = resp_tools["inspect_self_appearance"]
    assert "外观" in mirror_def["description"]
    assert "普通" in mirror_def["description"] and "勿调用" in mirror_def["description"]
    props = mirror_def["parameters"]["properties"]
    assert props["include_image"]["type"] == "boolean"
    assert props["include_image"]["default"] is True
    assert props["form"]["type"] == "string"
    assert props["form"]["enum"] == ["active", "q", "mature"]
    assert props["form"]["default"] == "active"
    assert mirror_def["parameters"]["additionalProperties"] is False

    chat_tools = {t["function"]["name"]: t for t in operation_tool_definitions(format="chat")}
    assert "inspect_self_appearance" in chat_tools

    # Strictly read-only: no outfit/form mutation tools exposed in operations.
    forbidden_write_fragments = ("outfit", "embodiment", "wardrobe", "form", "anchor")
    for name in ALL_OPERATION_TOOL_NAMES:
        if name == "inspect_self_appearance":
            continue
        assert not any(frag in name for frag in forbidden_write_fragments), name


def test_to_responses_input_converts_multimodal_user_parts_and_preserves_strings():
    uri = "data:image/png;base64,iVBORw0KGgo="
    messages = [
        {"role": "system", "content": "系统提示保持字符串"},
        {"role": "user", "content": "普通文本消息"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "[照镜子参考图]"},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        },
        {"role": "assistant", "content": "回复文本"},
    ]
    converted = to_responses_input(messages)
    assert converted[0] == {"role": "system", "content": "系统提示保持字符串"}
    assert converted[1] == {"role": "user", "content": "普通文本消息"}
    assert converted[2] == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "[照镜子参考图]"},
            {"type": "input_image", "image_url": uri, "detail": "auto"},
        ],
    }
    assert converted[3] == {"role": "assistant", "content": "回复文本"}


async def test_mirror_tool_attaches_multimodal_observation_without_bloating_tool_output(settings, store):
    embodiment = EmbodimentService(settings, store)
    custom = embodiment.create_outfit(
        "whale",
        {
            "outfit_id": "starlight_dress",
            "name": "星夜礼裙",
            "form_variant": "mature",
            "description": "深海星夜主题长裙。",
            "visual_guidance": "Starry deep-blue gown with fin ears.",
        },
    )
    wardrobe_png = _png_bytes("navy", (768, 768))
    embodiment.set_outfit_reference("whale", custom["outfit_id"], wardrobe_png)
    embodiment.update_state("whale", {"active_form": "mature", "active_outfit_id": custom["outfit_id"]})

    character = store.character("whale")
    base = build_base_node(character, channel="video_browsing")
    tree = create_context_tree(base)
    branch = fork_top_level_comment_branch(tree, objective="观众问你今天穿的是什么裙子。")

    seen_inputs: list[list[dict]] = []
    checkpoints: list[dict] = []

    class FakeResponsesLLM:
        async def create(self, wire_input, **kwargs):
            seen_inputs.append(wire_input)
            if len(seen_inputs) == 1:
                return ResponseTurn(
                    id="r1",
                    calls=(
                        {
                            "call_id": "call_mirror_1",
                            "name": "inspect_self_appearance",
                            "arguments": {"include_image": True, "form": "active"},
                        },
                    ),
                    text="",
                    raw={"usage": {"input_tokens": 20, "output_tokens": 10}},
                )
            return ResponseTurn(
                id="r2",
                calls=(),
                text="今天穿的是星夜长裙，刚照镜子确认过裙摆没乱。",
                raw={"usage": {"input_tokens": 40, "output_tokens": 15}},
            )

    runtime = SimpleNamespace(operation_llm=FakeResponsesLLM())
    tool_session = OperationToolSession(
        channel="video_browsing",
        character=character,
        account_id="acc1",
        store=store,
        settings=settings,
    )

    result = await run_tool_session(
        runtime,
        tree,
        branch.node_id,
        tool_session,
        tool_names=ALL_OPERATION_TOOL_NAMES,
        save_checkpoint=lambda cp: checkpoints.append(json.loads(json.dumps(cp))),
    )
    assert result.action == "speak"
    assert "星夜长裙" in result.text
    assert len(seen_inputs) == 2

    # Round 2 input must contain stripped function_call_output + transient multimodal user observation.
    round2_input = seen_inputs[1]
    tool_outputs = [item for item in round2_input if item.get("type") == "function_call_output"]
    assert len(tool_outputs) == 1
    output_payload = json.loads(tool_outputs[0]["output"])
    assert output_payload["ok"] is True
    assert output_payload["active_form"] == "mature"
    assert output_payload["active_outfit"]["outfit_id"] == "starlight_dress"
    assert output_payload["image_attached"] is True
    assert "image_data_uri" not in output_payload
    assert "data:image/" not in tool_outputs[0]["output"]

    # Checkpoints must stay small without base64 image data.
    assert len(checkpoints) >= 2
    assert "data:image/" not in json.dumps(checkpoints[1], ensure_ascii=False)
    assert "image_data_uri" not in json.dumps(checkpoints[1], ensure_ascii=False)

    # Multimodal observation is converted to input_image after function_call_output.
    multimodal_msgs = [
        item for item in round2_input if item.get("role") == "user" and isinstance(item.get("content"), list)
    ]
    assert len(multimodal_msgs) == 1
    parts = multimodal_msgs[0]["content"]
    assert parts[0]["type"] == "input_text"
    assert "照镜子参考图" in parts[0]["text"]
    assert parts[1]["type"] == "input_image"
    assert parts[1]["detail"] == "auto"
    assert parts[1]["image_url"].startswith("data:image/png;base64,")

    # Resuming from checkpoint[1] (right after tool result) must re-attach the multimodal observation
    # without saving base64 in the checkpoint.
    resumed_base = build_base_node(character, channel="video_browsing")
    resumed_tree = create_context_tree(resumed_base)
    resumed_branch = fork_top_level_comment_branch(resumed_tree, objective="观众问你今天穿的是什么裙子。")
    resumed_inputs: list[list[dict]] = []

    class ResumeResponsesLLM:
        async def create(self, wire_input, **kwargs):
            resumed_inputs.append(wire_input)
            return ResponseTurn(id="r_resumed", calls=(), text="还是这身星夜长裙。", raw={})

    resumed_session = OperationToolSession(
        channel="video_browsing",
        character=character,
        account_id="acc1",
        store=store,
        settings=settings,
    )
    resumed_result = await run_tool_session(
        SimpleNamespace(operation_llm=ResumeResponsesLLM()),
        resumed_tree,
        resumed_branch.node_id,
        resumed_session,
        tool_names=ALL_OPERATION_TOOL_NAMES,
        checkpoint=checkpoints[1],
    )
    assert resumed_result.action == "speak"
    assert len(resumed_inputs) == 1
    resumed_multimodal = [
        item for item in resumed_inputs[0] if item.get("role") == "user" and isinstance(item.get("content"), list)
    ]
    assert len(resumed_multimodal) == 1
    assert resumed_multimodal[0]["content"][1]["type"] == "input_image"

    # Calling unknown write-like tool does not mutate state.
    write_attempt = await tool_session.execute("set_outfit", {"outfit_id": "default_q_maid"})
    assert write_attempt["ok"] is False
    assert write_attempt["reason"] == "unknown_tool"
    assert embodiment.get_state("whale")["active_outfit_id"] == "starlight_dress"


async def test_mirror_tool_falls_back_cleanly_when_reference_image_unavailable(store):
    char = dict(store.character("whale"))
    char["id"] = "no_asset_oc"
    char["name"] = "无图角色"
    char["core"] = dict(char.get("core") or {}, appearance={"hair": "银白短发", "eyes": "琥珀色"})
    store.save_character(char)

    # Settings without runtime dir so no reference files exist on disk.
    no_runtime_settings = Settings(runtime=None)
    base = build_base_node(char, channel="video_browsing")
    tree = create_context_tree(base)
    branch = fork_top_level_comment_branch(tree, objective="聊聊发型")

    seen_inputs: list[list[dict]] = []

    class FakeLLM:
        async def create(self, wire_input, **kwargs):
            seen_inputs.append(wire_input)
            if len(seen_inputs) == 1:
                return ResponseTurn(
                    id="r1",
                    calls=(
                        {
                            "call_id": "call_no_img",
                            "name": "inspect_self_appearance",
                            "arguments": {"include_image": True, "form": "active"},
                        },
                    ),
                    text="",
                    raw={},
                )
            return ResponseTurn(id="r2", calls=(), text="银白短发配上琥珀色眼睛，很好认的。", raw={})

    tool_session = OperationToolSession(
        channel="video_browsing",
        character=char,
        account_id="acc1",
        store=store,
        settings=no_runtime_settings,
    )
    result = await run_tool_session(
        SimpleNamespace(operation_llm=FakeLLM()),
        tree,
        branch.node_id,
        tool_session,
        tool_names=ALL_OPERATION_TOOL_NAMES,
    )
    assert result.action == "speak"
    assert len(seen_inputs) == 2

    round2_input = seen_inputs[1]
    tool_out = next(item for item in round2_input if item.get("type") == "function_call_output")
    parsed = json.loads(tool_out["output"])
    assert parsed["ok"] is True
    assert parsed["physical_traits"]["hair"] == "银白短发"
    assert parsed["image_attached"] is False
    assert "image_unavailable_reason" in parsed
    assert not any(isinstance(item.get("content"), list) for item in round2_input)

    # Also verify invalid form and missing store fail gracefully.
    bad_form = await tool_session.execute("inspect_self_appearance", {"form": "chibi"})
    assert bad_form["ok"] is False
    assert bad_form["reason"] == "invalid_form"

    no_store_session = OperationToolSession(channel="video_browsing", character=char, account_id="acc1")
    unavailable = await no_store_session.execute("inspect_self_appearance", {})
    assert unavailable["ok"] is False
    assert unavailable["reason"] == "embodiment_unavailable"

    # Verify rendered messages have no leftover list content when image was unavailable.
    assert all(isinstance(msg["content"], str) for msg in render_openai_messages(tree, branch.node_id) if msg["role"] == "user")


async def test_browsing_turns_wires_embodiment_and_exposes_mirror_tool(browsing):  # noqa: F811
    captured: list[dict] = []
    EmbodimentService(browsing.settings, browsing.store).set_outfit_reference(
        "whale", "default_q_maid", _png_bytes("deepskyblue", (256, 256))
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if len(captured) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "resp_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_mirror",
                            "name": "inspect_self_appearance",
                            "arguments": json.dumps({"form": "q", "include_image": True}),
                        }
                    ],
                    "usage": {"input_tokens": 30, "output_tokens": 12},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "resp_2",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "今天是深蓝女仆装造型哦。"}]}],
                "usage": {"input_tokens": 45, "output_tokens": 12},
            },
        )

    client = ResponsesClient(browsing.settings.responses_config, "test-key")
    await client.client.aclose()

    def gateway(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 64})
        return handler(request)

    client.client = httpx.AsyncClient(base_url="http://offline.invalid/v1/", transport=httpx.MockTransport(gateway))
    browsing.runtime.operation_responses = client
    try:
        await browsing.preflight(for_automation=False)
        row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
        material = {
            "metadata": {"bvid": BV, "aid": 42, "title": "穿搭讨论", "parts": [{"cid": "11", "title": "P1", "duration": 10}]},
            "coverage": "all_available_cc",
            "parts": [{"cid": "11", "segments": [{"id": "11:0", "cid": "11", "start": 0.0, "end": 5.0, "text": "聊今天的穿搭"}]}],
        }
        decision = await browsing.decisions._response(
            row,
            material,
            {"target": {"bvid": BV, "oid": "42"}},
            {"11:0"},
            "top_level",
            {"lock_wait_seconds": 0},
            video_actions=False,
        )
    finally:
        await client.close()

    assert decision.action == "reply_public"
    assert "深蓝女仆装" in decision.text
    assert len(captured) == 2
    assert "inspect_self_appearance" in [t["name"] for t in captured[0]["tools"]]
    assert any(
        item.get("role") == "user"
        and isinstance(item.get("content"), list)
        and any(part.get("type") == "input_image" for part in item["content"])
        for item in captured[1]["input"]
    )


async def test_operation_images_pins_active_outfit_reference_and_passes_outfit_guidance(settings, store, monkeypatch):
    store.set("illustration_policy", {"use_memes": False, "generate_images": True})
    embodiment = EmbodimentService(settings, store)
    custom = embodiment.create_outfit(
        "whale",
        {
            "outfit_id": "summer_kimono",
            "name": "夏夜浴衣",
            "form_variant": "mature",
            "description": "靛蓝花纹夏夜浴衣与木屐。",
            "visual_guidance": "Custom kimono visual guidance: draw navy floral yukata and wooden geta.",
        },
    )
    pinned_png = _png_bytes("darkblue", (1024, 1024))
    pinned_sha = hashlib.sha256(pinned_png).hexdigest()
    embodiment.set_outfit_reference("whale", custom["outfit_id"], pinned_png)
    embodiment.update_state("whale", {"active_form": "mature", "active_outfit_id": custom["outfit_id"]})

    # Seed a baseline 'q' artwork reference so both 'q' and 'mature' variants bind on decide().
    q_png = _png_bytes("skyblue", (1024, 1024))
    q_sha = hashlib.sha256(q_png).hexdigest()
    q_dir = char_references._selection(settings, "whale", "q")
    q_dir.mkdir(parents=True, exist_ok=True)
    (q_dir / q_sha).write_bytes(q_png)
    (q_dir / "active").write_text(q_sha, encoding="ascii")

    service = ops_images.OperationImages(settings, store)
    scope = ops_images.ImageScope(account_id="owner", character_id="whale", channel="direct_message", source_id="thread-1")
    job = service.decide(
        scope,
        request_key="pin-test",
        context={"incoming": "想看你穿新浴衣的样子"},
        draft="好呀，给你看今天的夏夜浴衣。",
    )

    ref_rows = {
        row["variant"]: row
        for row in store.all("SELECT * FROM operation_image_references WHERE job_id=?", (job["job_id"],))
    }
    assert ref_rows["mature"]["source"] == "wardrobe"
    assert ref_rows["mature"]["sha256"] == pinned_sha
    assert set(ref_rows) == {"q", "mature"}

    material = service.material(scope, job["job_id"])
    assert material["embodiment"]["active_form"] == "mature"
    assert material["embodiment"]["active_outfit_id"] == "summer_kimono"
    assert material["embodiment"]["active_outfit_name"] == "夏夜浴衣"
    assert material["embodiment"]["visual_guidance"] == "Custom kimono visual guidance: draw navy floral yukata and wooden geta."

    # Mutate wardrobe reference and switch active form/outfit BEFORE _process executes.
    replacement_png = _png_bytes("crimson", (1024, 1024))
    embodiment.set_outfit_reference("whale", custom["outfit_id"], replacement_png)
    embodiment.update_state("whale", {"active_form": "q", "active_outfit_id": "default_q_maid"})

    submitted_payloads: list[dict] = []

    async def fake_choose(_settings, _material):
        return ImageBrief(variant="mature", kind="scene", prompt="Standing under festival lanterns")

    def gateway_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            submitted_payloads.append(json.loads(request.content))
            return httpx.Response(202, json={"id": "f" * 32})
        if request.url.path.endswith("/result"):
            return httpx.Response(200, content=pinned_png, headers={"content-type": "image/png"})
        return httpx.Response(200, json={"state": "completed", "seed": 7})

    monkeypatch.setattr(ops_images, "choose", fake_choose)
    monkeypatch.setattr(ops_images, "gateway_base", lambda _: "http://gateway/v1")
    monkeypatch.setattr(
        ops_images,
        "gateway",
        lambda _: httpx.AsyncClient(base_url="http://gateway/v1/", transport=httpx.MockTransport(gateway_handler)),
    )

    queued = store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],))
    await service._process(queued)
    status = service.status(scope, job["job_id"])
    assert status["status"] == "ready"
    assert status["reference_source"] == "wardrobe"
    assert status["reference_sha256"] == pinned_sha

    assert len(submitted_payloads) == 1
    sent = submitted_payloads[0]
    assert base64.b64decode(sent["reference_image_base64"]) == pinned_png
    assert "Custom kimono visual guidance: draw navy floral yukata and wooden geta." in sent["prompt"]
    assert "navy Mary Jane" not in sent["prompt"]
    assert "no inward knee collapse" in sent["prompt"]
    assert "no inward-pointing toes" in sent["prompt"]

    # Non-active variant ('q') still works cleanly and does NOT inherit the mature outfit's visual_guidance.
    async def choose_q(_settings, _material):
        return ImageBrief(variant="q", kind="reaction", prompt="Waving happily")

    monkeypatch.setattr(ops_images, "choose", choose_q)
    embodiment.update_state("whale", {"active_form": "mature", "active_outfit_id": custom["outfit_id"]})
    job_q = service.decide(
        scope,
        request_key="pin-test-q",
        context={"incoming": "来个Q版反应图"},
        draft="收到啦！",
    )
    submitted_payloads.clear()
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job_q["job_id"],)))
    assert service.status(scope, job_q["job_id"])["status"] == "ready"
    assert len(submitted_payloads) == 1
    assert "Custom kimono visual guidance" not in submitted_payloads[0]["prompt"]
