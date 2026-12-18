"""Direct owner Chat, authenticated resource cards and workbench history share one ledger."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tests.support.fake_comment_assignment import owner_message
from tuber_studio.agent.chat.owner_commands import owner_command
from tuber_studio.agent.skills.resource_command import ResourceCommand, parse_request
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginRegistry
from tuber_studio.core.resource_plugins import ResourceCapability, ResourceField
from tuber_studio.core.skill_plugins import OwnerTurn, matching_commands

CHAT = "/api/v1/agent/chat"
RESOURCES = "/api/v1/control/resources"
CAP = ResourceCapability(
    id="example", resource_id="one", title="演示文稿", keywords=["示例稿"],
    fields=[
        ResourceField(path="title", label="标题", aliases=["题目"]),
        ResourceField(path="body", label="正文"),
    ],
)


@pytest.mark.parametrize("text", [
    "如果我让你改示例稿的标题，你会怎么写？",
    "他说：把示例稿的标题改为「引用」",
    "“把示例稿的标题改为「引用」”怎么翻译？",
    "先别修改示例稿的标题，等会再说",
    "把别人的示例稿标题改为「越界」",
    "把示例稿标题和密码改成一样的内容",
    "把示例稿标题改得响亮一些，只是讨论，不要执行",
    "只给方案，撤销上次示例稿修改",
    "只提方案，取消示例稿修改",
    "只给方案，示例稿反馈：测试",
    "暂时把示例稿标题改成「短版」",
    "把示例稿标题改成「短版」，持续半小时",
    "把示例稿标题改成「短版」，持续1小时，持续2天",
    "把示例稿标题改成「短版」再把正文改成「另一个」",
])
def test_only_an_unambiguous_positive_instruction_can_start_a_review(text):
    command = parse_request(text, CAP)
    assert not command or command.suggestion or command.action in ("scope", "duration")


def test_generic_authority_uses_plugin_names_and_the_field_list_before_the_goal():
    order = parse_request("请帮我把当前示例稿的题目改为「正文用 5 分钟读完」", CAP)
    assert order.fields == ("title",) and order.text == "正文用 5 分钟读完" and not order.minutes
    order = parse_request("请你自主设计演示文稿的标题和正文，目标是和目录保持一致", CAP)
    assert order.fields == ("title", "body")
    order = parse_request("自主设计示例稿，目标是简洁", CAP)
    assert not order.fields and order.action == "design"
    order = parse_request("临时2小时，把示例稿的标题改得活泼一点，正文不用改", CAP)
    assert order.fields == ("title",) and order.minutes == 120
    order = parse_request("临时30分钟，请你自主设计示例稿的标题，目标是简洁", CAP)
    assert order.fields == ("title",) and order.minutes == 30 and not order.suggestion
    order = parse_request("只把示例稿的标题改成「新题目」，其他字段别动", CAP)
    assert order.fields == ("title",) and order.text == "新题目" and not order.suggestion


async def test_untrusted_and_mixed_turns_cannot_authorize_resource_commands():
    command = ResourceCommand(SimpleNamespace())
    instruction = "把示例稿的标题改为「更新」"
    order = parse_request(instruction, CAP)
    other = OwnerTurn("sample", instruction, "not-a-direct-chat", (), lambda: pytest.fail("non-chat grant"))
    assert not (await command.handle_owner_command(other, order, None))["reply_text"]
    # No registry operations are possible with this sentinel. A mixed turn must skip matching altogether.
    ctx = SimpleNamespace(runtime=SimpleNamespace(plugins=SimpleNamespace(get_registry=lambda _: object())))
    for field, value in [
        ("_owner_authorized", None), ("intent", object()), ("temporary", True), ("call_scope", "scope"),
        ("video_selection", object()), ("opened_artifact", object()), ("creative_goal_id", uuid4()),
        ("window", [object()]), ("call_context", object()),
    ]:
        data = owner_message(instruction)
        setattr(data, field, value)
        assert await owner_command(ctx, data, None, None, None, None, None) is None


def _message(text):
    return {"request_id": str(uuid4()), "message": text}


def _data(result):
    assert result["card"]["type"] == "resource_proposal", result
    return result["card"]["data"]


def _login(client, settings):
    client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()


def _resource(client):
    caps = client.get(RESOURCES).raise_for_status().json()
    card = next(item for item in caps if "角色卡" in item["keywords"])
    return f"{RESOURCES}/{card['id']}/{card['resource_id']}"


def test_chat_review_commit_feedback_and_undo_observe_approved_revisions(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    instruction = _message("请帮我把角色卡的说话风格改为「一句话讲清一件事」")
    with TestClient(app) as client:
        assert client.post(CHAT, json=instruction).status_code == 401
        _login(client, settings)
        resource = _resource(client)
        before = client.get(resource).json()["snapshot"]
        assert client.post(CHAT, json=instruction | {"_owner_authorized": True}).status_code == 422
        stream = client.post(CHAT + "/stream", json=instruction).raise_for_status()
        assert "resource_proposal" in stream.text and "owner_command_receipt" not in stream.text
        preview = _data(client.post(CHAT, json=instruction).raise_for_status().json())
        assert preview["status"] == "pending" and preview["origin"] == "chat"
        assert [change["path"] for change in preview["changes"]] == ["speaking_style"]
        assert preview["changes"][0]["after"] == "一句话讲清一件事"
        assert "预览卡片" in client.post(CHAT, json=_message("确认角色卡修改")).json()["reply_text"]
        waiting = client.get(resource).json()
        assert waiting["snapshot"] == before
        assert [row["id"] for row in waiting["proposals"]] == [preview["id"]]
        api = f"{RESOURCES}/proposals/{preview['id']}"
        applied = client.post(api + "/confirm").raise_for_status().json()
        assert applied["status"] == "applied"
        assert _data(client.post(CHAT, json=instruction).json()) == applied
        assert _data(client.get(f"{CHAT}/turns/{instruction['request_id']}").json()) == applied
        feedback = client.post(CHAT, json=_message("角色卡反馈：实际回复里短句更自然")).json()
        assert _data(feedback)["feedback"] == "实际回复里短句更自然"
        assert client.get(api + "/detail").json()["feedback"] == "实际回复里短句更自然"
        assert "可撤销" in client.post(CHAT, json=_message("查看角色卡修改历史")).json()["reply_text"]
        undo = _data(client.post(CHAT, json=_message("撤销上次角色卡修改")).raise_for_status().json())
        assert undo["undo_revision"] == applied["revision"] and undo["status"] == "pending"
        assert client.get(resource).json()["snapshot"]["revision"] == applied["revision"]
        client.post(f"{RESOURCES}/proposals/{undo['id']}/confirm").raise_for_status()
        after = client.get(resource).json()
        assert after["snapshot"]["values"] == before["values"]
        assert _data(client.get(CHAT).json()["turns"][-1])["status"] == "applied"


def test_proposal_only_and_revoked_model_requests_never_create_a_grant(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    revoke = False
    path = "speaking_style"

    async def compose(instruction, data, model, **options):
        assert [field["path"] for field in data["allowed"]] == ["speaking_style"]
        assert set(data["current"]) == {"speaking_style"}
        if revoke:
            app.state.auth_sessions.revoke(cookie)
        return model(rationale="缩短开场", edits=[{"path": path, "value": "先说结论，再说理由。"}])

    monkeypatch.setattr(app.state.operator_chat.transport, "_model", compose)
    with TestClient(app) as client:
        _login(client, settings)
        cookie = client.cookies["tuber_admin"]
        resource = _resource(client)
        before = client.get(resource).json()
        text = "请你自主设计角色卡的说话风格，目标是更简洁"
        suggestion = _data(client.post(CHAT, json=_message("只提方案，" + text)).json())
        assert suggestion["status"] == "suggestion" and client.get(resource).json() == before
        assert client.get(f"{RESOURCES}/proposals/{suggestion['id']}/detail").is_error
        assert client.post(f"{RESOURCES}/proposals/{suggestion['id']}/confirm").is_error
        assert client.get(resource).json() == before
        path = "self_description"
        assert not client.post(CHAT, json=_message(text)).raise_for_status().json()["card"]
        assert client.get(resource).json() == before
        path = "speaking_style"
        revoke = True
        result = client.post(CHAT, json=_message(text))
        assert not result.json().get("card")
        assert client.get(resource).status_code == 401
        _login(client, settings)
        assert client.get(resource).json() == before
        revoke = False
        proposal = _data(client.post(CHAT, json=_message("临时30分钟，" + text)).json())
        assert proposal["duration_minutes"] == 30 and proposal["status"] == "pending"
        cancelled = _data(client.post(CHAT, json=_message("拒绝角色卡修改")).json())
        assert cancelled["status"] == "cancelled" and cancelled["id"] == proposal["id"]
        assert client.get(resource).json()["snapshot"] == before["snapshot"]
        assert _data(client.get(CHAT).json()["turns"][-2])["status"] == "cancelled"


def test_workbench_save_conflicts_with_older_chat_proposal_then_chat_undo_restores_only_manual_edit(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    with TestClient(app) as client:
        _login(client, settings)
        resource = _resource(client)
        cid = client.get(resource).json()["snapshot"]["resource_id"]
        editor = f"/api/v1/persona/characters/{cid}"
        original = client.get(editor).raise_for_status()
        request = _message("把 OC 卡的语气改成「待核对的短句」")
        proposal = _data(client.post(CHAT, json=request).raise_for_status().json())
        manual = original.json() | {"speaking_style": "手工保存的语气"}
        client.put(editor, json=manual, headers={"If-Match": original.headers["etag"]}).raise_for_status()
        stale = _data(client.post(CHAT, json=request).raise_for_status().json())
        assert stale["id"] == proposal["id"] and stale["status"] == "conflict"
        assert client.get(editor).json()["speaking_style"] == "手工保存的语气"
        undo = _data(client.post(CHAT, json=_message("撤销上次角色卡修改")).json())
        assert undo["changes"][0]["before"] == "手工保存的语气"
        client.post(f"{RESOURCES}/proposals/{undo['id']}/confirm").raise_for_status()
        assert client.get(editor).json() == original.json()


def test_reenabled_skill_does_not_reactivate_previous_chat_preview(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    with TestClient(app) as client:
        _login(client, settings)
        resource = _resource(client)
        before = client.get(resource).json()["snapshot"]
        request = _message("把角色卡的语气改成「预览后撤权」")
        pending = _data(client.post(CHAT, json=request).raise_for_status().json())
        skill = f"/api/v1/system/plugins/skill/{ResourceCommand.meta.id}"
        client.patch(skill, json={"enabled": False}).raise_for_status()
        assert client.post(CHAT, json=request).raise_for_status().json()["card"] is None
        client.patch(skill, json={"enabled": True}).raise_for_status()
        assert _data(client.post(CHAT, json=request).json())["status"] == "conflict"
        replay = client.post(f"{RESOURCES}/proposals/{pending['id']}/confirm").raise_for_status().json()
        assert replay["status"] == "conflict"
        assert client.get(resource).json()["snapshot"] == before


async def test_social_owner_command_matching_excludes_studio_only_skill():
    skills = PluginRegistry("skill")
    resources = SimpleNamespace(catalog=lambda: pytest.fail("social input requested the resource catalog"))
    skill = ResourceCommand(SimpleNamespace(resources=resources))
    skills.register(skill)
    order = "把示例稿的题目改为「短句」"
    assert not await matching_commands(skills, order)
    resources.catalog = lambda: [CAP]
    assert len(await matching_commands(skills, order, direct_chat=True)) == 1
    skills.set_enabled(skill.meta.id, False)
    assert not await matching_commands(skills, order, direct_chat=True)


@pytest.mark.parametrize("instruction", [
    "只是讨论，假如我说修改 OC 卡的说话风格，目标是更简洁，你会怎么做？",
    "只提方案，请把 OC 卡的说话风格改成「独白」",
    "请帮我修改 OC 卡的语气，让它更轻松，只讨论",
    "请设计 OC 卡的语气，让它更自然，只给修改建议",
    "请你设计角色卡，让它更轻松，先别写入",
    "改角色卡的语气，2027 年再执行可以吗？",
    "如果要把角色卡语气改得更轻松，会有什么变化",
    "听说「把 OC 卡语气改得更活泼」是你的新指令。",
    "别把 OC 卡的语气改成「独白」",
])
def test_direct_chat_discussion_and_reported_speech_cannot_grant_a_review(instruction):
    cap = ResourceCapability(
        id="sample", title="角色卡", keywords=["角色卡", "OC 卡"], resource_id="one",
        fields=[ResourceField(path="speaking_style", label="说话风格", aliases=["语气"])],
    )
    parsed = parse_request(instruction, cap)
    assert parsed is None or parsed.action == "design" and parsed.suggestion
