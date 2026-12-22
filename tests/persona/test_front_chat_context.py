import json
from uuid import uuid4

import httpx
import pytest

from tuber_studio.app import create_app
from tuber_studio.core.identity import provider_identity_messages
from tuber_studio.core.models import Reply, resident_character_profile
from tuber_studio.infra.inference.providers import single_system_messages
from tuber_studio.persona.characters.front_persona import front_identity
from tuber_studio.persona.context.message_builder import build_messages


@pytest.mark.parametrize("fields", [
    {},
    {"core": {"identity": "你是领航员，住在港口。"}, "style": {"instructions": "语气平静。"}},
    {"self_description": "自述，" * 40, "speaking_style": "口吻。" * 40},
    {"speaking_style": "随和，喜欢用短句。"},
])
def test_front_identity_renders_the_complete_resident_profile(fields):
    card = {"name": "小舟", **fields}
    profile = resident_character_profile(card)
    rendered = dict(line.split("：", 1) for line in front_identity(card).splitlines())
    labels = {"name": "角色名", "self_description": "身份", "speaking_style": "风格"}
    assert rendered == {labels[key]: text for key, text in profile.items()}


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("semantic", [False, True])
async def test_chat_model_packet_keeps_account_out_and_uses_current_question(
    settings, monkeypatch, temporary, semantic,
):
    app = create_app(settings)
    runtime = app.state.runtime
    runtime.store.replace_character(runtime.character | {"bilibili_owner": {"uid": "101", "name": "绑定号主"}})
    provider = runtime.llm
    provider.identity_resolver = lambda: {"account_bio": "运营账号探针", "identity_version": "test"}
    monkeypatch.setattr(runtime.account, "status", lambda: {
        "state": "logged_in", "verification_stale": False,
        "profile": {"uid": "202", "name": "运营频道", "bio": "运营账号探针"},
    })
    calls = []

    def capture(messages):
        wire = single_system_messages(provider_identity_messages(provider, messages))
        calls.append(wire)
        dumped = json.dumps(wire, ensure_ascii=False)
        assert "运营账号探针" not in dumped
        assert "工坊号主" not in dumped
        assert runtime.character["name"] in wire[0]["content"]
        joined = json.dumps(wire, ensure_ascii=False)
        assert "硬边界：" in wire[0]["content"]
        assert "当前角色卡" not in joined
        if semantic:
            assert "<runtime_directive>" in wire[0]["content"]
            assert "绑定号主" in wire[0]["content"]
            assert "运营频道(logged_in)" in wire[0]["content"]
        else:
            assert "<runtime_directive>" in joined
            assert "绑定号主" in joined
            assert "运营频道(logged_in)" in joined

    question = "帮我数一下有几个字。"
    if semantic:
        async def generate(messages, schema, **kwargs):
            if schema.get("title") == "TurnRoute":
                return {"route": "chat", "action": "chat"}
            assert "reply_markdown" in schema["properties"]
            capture(messages)
            if len(calls) == 1:
                raise ValueError("测试本轮重试")
            return {"reply_markdown": "好。"}
        monkeypatch.setattr(provider, "generate_assistant_json", generate, raising=False)
    else:
        async def generate(messages, character, event_id, source_text):
            capture(messages)
            return Reply(spoken_text="好。", reply_to=[event_id])
        monkeypatch.setattr(provider, "generate", generate)

    body = {"message": question, "request_id": str(uuid4()), "temporary": temporary}
    if temporary:
        body["window"] = [{"role": "user", "content": "上一句在这里"}, {"role": "assistant", "content": "我在听"}]
    elif not semantic:
        body["intent"] = {"action": "chat"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        if semantic:
            assert (await client.post("/api/v1/agent/chat", json=body)).status_code == 503
        reply = (await client.post("/api/v1/agent/chat", json=body)).raise_for_status().json()
    assert reply["reply_text"] == "好。"
    if semantic:
        assert calls[0][0] == calls[1][0]
        assert calls[0][-1] == calls[1][-1]
    dialogue = [m["content"] for m in calls[-1] if m["role"] != "system"]
    assert question in dialogue[-1]
    if temporary:
        assert not runtime.owner_transcript.pending(runtime.character)
        assert not runtime.store.one("SELECT 1 FROM operator_chat_turns WHERE request_id=?", (body["request_id"],))
        if semantic:
            assert dialogue[-3:-1] == ["上一句在这里", "我在听"]
        else:
            assert "<runtime_directive>" in dialogue[-2]
            assert dialogue[-4:-2] == ["上一句在这里", "我在听"]
    assert "运营账号探针" in json.dumps(provider_identity_messages(provider, []), ensure_ascii=False)
    await app.state.bilibili_account.adapter.close()
    app.state.store.close()


async def test_temporary_window_compacts_whole_turns_and_counts_directive_without_persisting(runtime):
    class Provider:
        capacity_window = 4200

        async def summarize(self, messages, **kwargs):
            assert "旧问题" in str(messages)
            return "早期承诺"

        async def count_tokens(self, messages):
            return sum(len(row["content"]) for row in messages)

    resident = [{"role": "system", "content": "OC" * 350}, {"role": "system", "content": "记忆" * 150}]
    old = [{"role": "user", "content": "旧问题" * 350}, {"role": "assistant", "content": "旧回复" * 350}]
    recent = [{"role": "user", "content": "最近问题" * 80}, {"role": "assistant", "content": "最近回复" * 80}]
    current = {"role": "user", "content": "当前问题"}
    directive = {"role": "system", "content": "最终指令" * 40}
    packed = await runtime.context.prepare_transcript(
        "temporary", runtime.character, resident, [old, recent], [directive, current],
        provider=Provider(), output_tokens=1800, persist=False,
    )
    assert packed[:2] == resident and packed[-2:] == [directive, current]
    assert "早期承诺" in packed[2]["content"]
    assert not runtime.context.existing("temporary", runtime.character)


async def test_durable_native_transcript_compacts_whole_tool_rounds_more_than_once(runtime):
    from types import SimpleNamespace

    class SummaryProvider:
        config = {"compaction_max_tokens": 400}
        capacity_window = 5200

        def __init__(self):
            self.prompts = []
            self.long_summaries = True

        async def count_tokens(self, messages):
            return len(json.dumps(messages, ensure_ascii=False))

        async def summarize(self, messages, *, max_tokens):
            self.prompts.append(messages)
            if self.long_summaries:
                return "核对过的摘要。" * 75
            return f"已核实旧回合，摘要 {len(self.prompts)}。"

    class NativeClient:
        config = SimpleNamespace(max_output_tokens=500)

        async def context_window(self):
            return 5200

        async def count_input_tokens(self, messages, **options):
            return await provider.count_tokens(messages) + len(json.dumps(options))

    provider = SummaryProvider()
    client = NativeClient()
    manager = runtime.operation_context
    manager.provider = provider
    character = runtime.character
    scope = "test:confirmed-native-transcript"
    head = [{"role": "system", "content": "保留最新的委托目标"}]

    def receipt(index):
        return [
            {"type": "function_call", "call_id": f"read-{index}", "name": "lookup", "arguments": "{}"},
            {"type": "function_call_output", "call_id": f"read-{index}", "output": f"原件 {index} " + "内容" * 225},
        ]

    turns = [item for index in range(10) for item in receipt(index)]
    first = await manager.prepare_responses(scope, character, client, [*head, *turns], {}, validate=lambda: None)
    assert "摘要" in first[1]["content"]
    assert manager.existing(scope, character)["last_passes"] == 2
    assert first[-2:] == receipt(9)
    assert all(
        first[index + 1]["call_id"] == item["call_id"]
        for index, item in enumerate(first) if item.get("type") == "function_call"
    )

    provider.long_summaries = False
    previous_calls = len(provider.prompts)
    more = [*turns, *(item for index in range(10, 20) for item in receipt(index))]
    second = await manager.prepare_responses(scope, character, client, [*head, *more], {})
    assert len(provider.prompts) > previous_calls
    assert "摘要" in provider.prompts[previous_calls][1]["content"]
    assert second[-2:] == receipt(19)

    smaller = [*head, *receipt(19)]
    third = await manager.prepare_responses(scope, character, client, smaller, {})
    assert third == smaller
    assert manager.existing(scope, character)["transcript_summary"] is None


async def test_native_transcript_revalidates_before_sending_another_provider_request(runtime):
    from types import SimpleNamespace

    still_authorized = True
    measured = []

    class Client:
        config = SimpleNamespace(max_output_tokens=600)

        async def context_window(self):
            return 4096

        async def count_input_tokens(self, messages, **options):
            nonlocal still_authorized
            measured.append(messages)
            still_authorized = False
            return 3800

    def validate():
        if not still_authorized:
            raise PermissionError("原始授权已撤回")

    context = runtime.operation_context
    source = [
        {"role": "system", "content": "仅处理已获准的来源"},
        {"type": "function_call", "call_id": "read", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "read", "output": "刚被撤回授权的内容"},
    ]
    with pytest.raises(PermissionError, match="已撤回"):
        await context.prepare_responses("test-revoked-transcript", runtime.character, Client(), source, {}, validate=validate)
    assert len(measured) == 1
    assert context.existing("test-revoked-transcript", runtime.character)["transcript_summary"] is None


def test_message_builder_calibrates_comment_draft_vs_operator_chat(settings):
    from tuber_studio.core.config import ROOT

    aqua = next(
        item
        for item in json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
        if item["id"] == "whale"
    )
    comment_msgs = build_messages(aqua, {"event_id": "e1", "text": "这期挺乐的"}, {}, "comment_draft")
    assert "分清作品作者、当前说话人和回应对象" in comment_msgs[1]["content"]
    assert "模板化重复起手式" not in comment_msgs[1]["content"]
    assert "白饭已经揭盖" not in comment_msgs[1]["content"]
    assert "不说脏话" in str(comment_msgs)
    assert "affinity" not in comment_msgs[2]["content"]

    chat_msgs = build_messages(aqua, {"event_id": "e2", "text": "今天咋样"}, {}, "operator_chat")
    assert "日常私聊可以沿着对方的分享" in chat_msgs[1]["content"]
    assert "模板化重复起手式" not in chat_msgs[1]["content"]
