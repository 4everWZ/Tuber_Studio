"""Unified Control Plane workbench tool, capability directory, readback, and T0/T2 split tests."""

import json
from uuid import uuid4

import httpx
import pytest

from tests.support.agent_helpers import call, gateway, until
from tuber_studio.agent.chat.lookup import workbench_tools
from tuber_studio.agent.control import ControlRegistry
from tuber_studio.agent.tasks.tools import create_task_runtime
from tuber_studio.app import create_app


@pytest.fixture
async def studio(settings):
    app = create_app(settings)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        yield app.state.runtime, client


def turn(text):
    return {"request_id": str(uuid4()), "message": text}


@pytest.mark.parametrize(
    "question",
    [
        "小鱼，今天怎么样了",
        "你在干什么呀",
        "你觉得你能做什么梦？",
    ],
)
async def test_unbound_chat_proposals_stay_in_chat(studio, monkeypatch, question):
    runtime, client = studio
    calls = []

    async def generate(messages, schema, **options):
        calls.append(schema["title"])
        if schema["title"] == "TurnRoute":
            assert "可选设置分组" not in str(messages)
            return {"route": "chat", "action": "chat"}
        assert schema["title"] == "FrontDialogueReply"
        return {"reply_markdown": "我在这儿陪你呢。"}

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    result = (await client.post("/api/v1/agent/chat", json=turn(question))).raise_for_status().json()
    assert result["reply_text"] == "我在这儿陪你呢。" and not result.get("tool_receipt")
    assert calls == ["TurnRoute", "FrontDialogueReply"]
    assert not runtime.store.one("SELECT 1 FROM agent_tasks")


async def test_owner_identity_uses_current_binding_with_stale_chat_history(studio, monkeypatch):
    runtime, client = studio
    char = runtime.character
    runtime.store.replace_character(char | {"bilibili_owner": {"uid": "123", "name": "新号主"}})
    stale_reply = "我住在旧灯塔的阁楼里。"

    async def generate(messages, schema, **options):
        if schema["title"] == "TurnRoute":
            return {"route": "chat", "action": "chat"}
        assert schema["title"] == "FrontDialogueReply"
        if messages[-1]["content"] == "你住在哪里？":
            return {"reply_markdown": stale_reply}
        directive = next(
            (m["content"] for m in reversed(messages) if "<runtime_directive>" in str(m.get("content") or "")),
            messages[-2]["content"] if len(messages) >= 2 else messages[0]["content"],
        )
        assert stale_reply not in messages[0]["content"]
        assert stale_reply not in directive
        has_owner = "绑定账号所有者：新号主 (UID:123)" in directive
        return {"reply_markdown": "我的主人是新号主呀。" if has_owner else "我还没有绑定 B 站主人呀。"}

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    old = turn("你住在哪里？")
    (await client.post("/api/v1/agent/chat", json=old)).raise_for_status()
    for text in ("小鱼，你的主人是谁呀", "我说你的主人呀", "养你的那位叫什么名字呀？"):
        result = (await client.post("/api/v1/agent/chat", json=turn(text))).raise_for_status().json()
        assert result["reply_text"] == "我的主人是新号主呀。" and result["reply_format"] in {"plain", "markdown"}
    history = (await client.get("/api/v1/agent/chat/turns/" + old["request_id"])).raise_for_status().json()
    assert history["reply_text"] == stale_reply
    runtime.store.replace_character(char | {"bilibili_owner": None})
    result = (await client.post("/api/v1/agent/chat", json=turn("你的主人是谁？"))).raise_for_status().json()
    assert result["reply_text"] == "我还没有绑定 B 站主人呀。"


async def test_control_read_mode_is_read_only_and_ends_when_topic_changes(studio, monkeypatch):
    runtime, client = studio
    first, followup, unrelated = "查一下直播画布的设置。", "那画布高度呢？", "今天过得怎样？"

    async def generate(messages, schema, **options):
        if schema["title"] == "FrontDialogueReply":
            return {"reply_markdown": "还不错呀。"}
        assert schema["title"] == "TurnRoute"
        payload = json.loads(messages[-1]["content"])
        text = payload["message"]
        if text == unrelated:
            return {"route": "chat", "action": "chat"}
        if text == followup and (payload.get("latest_tool") or {}).get("group") != "live":
            return {"route": "chat", "action": "chat"}
        return {
            "route": "direct_action",
            "action": "configure_control",
            "control_domains": ["live"],
            "control_mode": "read",
        }

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    before = runtime.live.media.scene()
    for index, text in enumerate((first, followup, unrelated, followup)):
        result = (await client.post("/api/v1/agent/chat", json=turn(text))).raise_for_status().json()
        if text == first:
            assert result["tool_receipt"]["action"] == "read"
            assert result["tool_receipt"]["values"]["scene.height"] == before["height"]
        elif index == 1:
            assert result["tool_receipt"]["values"] == {"scene.height": before["height"]}
        else:
            assert "tool_receipt" not in result
    assert "tool_receipt" not in result and runtime.live.media.scene() == before


async def test_capability_discovery_reads_control_registry_without_writes(studio, monkeypatch):
    runtime, client = studio
    char = runtime.character["id"]
    before = runtime.pets.state(char), runtime.browsing.policy()
    registry = ControlRegistry.for_runtime(runtime)

    async def generate(messages, schema, **options):
        assert schema["title"] == "TurnRoute"
        return {"route": "instant_read", "action": "workbench_capabilities"}

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    response = await client.post("/api/v1/agent/chat", json=turn("先告诉我你能调什么"))
    text = response.raise_for_status().json()["reply_text"]
    assert text == workbench_tools.capabilities(runtime)["reply_text"]
    assert "直播与演出" in text and "自主运营与渠道" in text and "系统状态" in text and "后台" in text
    if registry.has_domain("persona"):
        assert "角色、宠物与记忆" in text
    assert before == (runtime.pets.state(char), runtime.browsing.policy())


async def test_pet_selection_via_control_plane_is_replayable_and_rejects_character_switch(studio, monkeypatch):
    runtime, client = studio
    registry = ControlRegistry.for_runtime(runtime)
    if not registry.has_domain("persona"):
        pytest.skip("persona domain requires P2-A merge")
    char = runtime.character["id"]
    options = (await runtime.pets.options(char))["items"]
    picked = next(item for item in options if "cheerful" in item["emotions"] and not item["is_default"])

    async def generate(messages, schema, **options):
        if schema["title"] == "TurnRoute":
            return {
                "route": "direct_action",
                "action": "configure_control",
                "control_domains": ["persona"],
                "control_scope_hint": "persistent",
            }
        assert schema["title"] == "ControlBatch"
        return {
            "scope": "persistent",
            "scope_source": "explicit",
            "ops": [
                {"domain": "persona", "target": "pets.selected_asset_id", "value": picked["asset_id"]},
            ],
        }

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    body = turn("换个开心的鱼鱼")
    first = (await client.post("/api/v1/agent/chat", json=body)).raise_for_status().json()
    assert first["card"]["type"] == "control_receipt"
    saved = runtime.pets.state(char)
    assert saved["selected_asset_id"] == picked["asset_id"]
    assert (await client.post("/api/v1/agent/chat", json=body)).raise_for_status().json() == first

    # Character switch rejects replay with 409.
    other = runtime.store.save_character(runtime.character | {"id": "pet-layout-fixture"})
    await runtime.activate(other["id"])
    replay_other = await client.post("/api/v1/agent/chat", json=body)
    assert replay_other.status_code == 409


async def test_video_narration_speed_from_chat_and_workbench(studio, monkeypatch):
    runtime, client = studio
    videos = "/api/v1/operations/videos"
    target = "system.video.default_narration_speed"

    async def generate(messages, schema, **options):
        if schema["title"] == "TurnRoute":
            return {"route": "direct_action", "action": "configure_control", "control_domains": ["system"],
                    "control_scope_hint": "persistent"}
        assert schema["title"] == "ControlBatch"
        return {"scope": "persistent", "scope_source": "explicit", "ops": [
            {"domain": "system", "target": target, "value": 1.75},
        ]}

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    (await client.put(videos + "/policy", json={"default_narration_speed": 1.5})).raise_for_status()
    before = runtime.remotion_skill.policy().model_dump()
    body = turn("把视频讲述的默认配音速度调为1.75倍")
    updated = (await client.post("/api/v1/agent/chat", json=body)).raise_for_status().json()
    assert updated["card"]["type"] == "control_receipt"
    diff = next(item for item in updated["card"]["data"]["diffs"] if item["target"] == target)
    assert diff["before"] == 1.5 and diff["after"] == 1.75
    assert (await client.get(videos)).json()["policy"] == before | {"default_narration_speed": 1.75}
    assert (await client.post("/api/v1/agent/chat", json=body)).json() == updated


async def test_mixed_t0_and_t2_request_splits_t2_without_regex_block(studio, monkeypatch):
    runtime, client = studio
    memory_before = runtime.daily_memory.preference(runtime.memory_organizer.scope())

    async def generate(messages, schema, **options):
        if schema["title"] == "TurnRoute":
            return {
                "route": "direct_action",
                "action": "configure_control",
                "control_domains": ["live", "system"],
                "control_scope_hint": "persistent",
            }
        assert schema["title"] == "ControlBatch"
        return {
            "scope": "persistent",
            "scope_source": "explicit",
            "ops": [
                {"domain": "live", "target": "music.cooldown_seconds", "value": 47},
                {"domain": "system", "target": "system.history_master_switch", "value": False},
            ],
        }

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)
    message = "把点歌冷却改成47秒，同时关闭历史引用。"
    mixed = turn(message)
    updated = (await client.post("/api/v1/agent/chat", json=mixed)).raise_for_status().json()
    assert updated["card"]["type"] == "control_receipt"
    assert updated["card"]["data"]["diffs"][0]["target"] == "music.cooldown_seconds"
    assert updated["card"]["data"]["diffs"][0]["after"] == 47
    assert updated["card"]["data"]["blocked_t2"][0]["target"] == "system.history_master_switch"
    assert updated["card"]["data"]["blocked_t2"][0]["settings_href"] == "#settings"
    assert runtime.live.media.config()["cooldown_seconds"] == 47
    assert runtime.daily_memory.preference(runtime.memory_organizer.scope()) == memory_before
    assert not runtime.store.one("SELECT 1 FROM agent_tasks")

    # Next independent task is not bound to the previous control turn.
    async def delegate(messages, schema, **kwargs):
        assert schema["title"] == "TurnRoute"
        assert json.loads(messages[-1]["content"])["message"] == goal
        return {"route": "delegate_task", "action": "agent_task"}

    goal = "交给后台准备一份私有交接便笺，先查当前的直播状态。"
    body = turn(goal)
    monkeypatch.setattr(runtime.llm, "generate_assistant_json", delegate, raising=False)
    accepted = (await client.post("/api/v1/agent/chat", json=body)).raise_for_status().json()
    assert accepted["card"]["type"] == "agent_task" and runtime.tasks.current(body["request_id"])["goal"] == goal


async def test_owner_settings_cannot_be_dispatched_by_responses(runtime, store, monkeypatch):
    def forged(payload):
        names = {tool["name"] for tool in payload["tools"]}
        assert not {"pet_settings", "daily_settings", "operation_control", "configure_control"}.intersection(names)
        assert {"web_search", "inspect_video"}.issubset(names)
        return [call("daily_settings", {"changes": {"history_enabled": True}}, "outside")]

    gateway(runtime.settings, monkeypatch, forged)
    tasks = create_task_runtime(runtime, store, None)
    identity = str(uuid4())
    tasks.create(identity, "研究一个视频并留份记录")
    tasks.start()
    try:
        await until(lambda: tasks.current(identity)["status"] == "failed")
        assert not tasks.current(identity)["steps"]
    finally:
        await tasks.close()
