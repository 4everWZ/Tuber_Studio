"""Operations prose stays intact, while live speech and delivery identity stay bounded."""

import copy
import json
from urllib.parse import parse_qs

import httpx
import pytest

from tests.support.builders import (
    browsing as browsing,
)
from tests.support.builders import (
    browsing_finished as browsing_finished,
)
from tests.support.builders import (
    comments as comments,
)
from tests.support.builders import (
    dm_finished as finished,
)
from tests.support.builders import (
    draft,
    incoming,
    public_memory,
)
from tests.support.builders import (
    messages as messages,
)
from tests.support.builders import (
    service as service,
)
from tests.support.fake_providers import providers as providers
from tests.support.http_isolation import adapter_factory as adapter_factory
from tuber_studio.core.models import OperationReply, Reply
from tuber_studio.core.text import (
    MAX_OPERATION_TEXT_BYTES,
    operation_output_diagnostics,
    validate_comment_body,
    validate_operation_text,
)
from tuber_studio.infra.inference.settings import proposal
from tuber_studio.infra.inference.video_vision import (
    ApiVideoEvidenceProvider,
    VideoVisionAdmissionRequired,
    VideoVisionConfig,
)
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.persona.context.message_builder import build_messages

LONG_TEXT = "\n".join(f"第{i}段，鱼鱼顺着这件事聊一聊自己的想法，也听听你接下来怎么说。" for i in range(80))


@pytest.mark.parametrize("text", [
    '看完啦？”}、explanation:“接着聊一下”，reply_target:{',
    '这段看懂了。”}{',
    '这个画面很好看，evidence_ids:[',
    '{"action":"reply_public","text":"看懂啦","reason":"specific_detail"}',
])
def test_comment_body_rejects_response_protocol(text):
    with pytest.raises(ValueError, match="结构"):
        validate_comment_body(text)


@pytest.mark.parametrize("text", [
    '本鱼想试试！（哈哈）你说的“括号”是 {x} 吧？',
    '注释里用了 `reply_target: {`，结尾补 `}` 就好了。',
    '原句是“reply_target: {}”，可以翻成回复目标。',
    '他说“这行是右花括号 }”。',
    'JSON 示例是 {"name":"小鲸"}。',
])
def test_comment_body_preserves_prose_and_technical_literals(text):
    assert validate_comment_body(text) == text


@pytest.mark.parametrize(
    ("text", "loop"),
    [
        ("选默认配置，选默认配置，选默认配置。然后点保存。", True),
        ("选择一或者二选择一或者二选择一或者二", True),
        ("记忆那一步选择一或者二选一或者二选二。", True),
        ("选默认配置，选默认配置。", False),
        ("哈哈哈哈哈哈哈哈，白饭白饭白饭！", False),
        ("先看第一帧，再看第二帧，最后看第三帧。", False),
    ],
)
def test_adjacent_phrase_loop_distinguishes_short_stutters_from_natural_echoes(text, loop):
    result = operation_output_diagnostics(text)
    assert result["adjacent_phrase_loop"] is loop and result["needs_review"] is loop


def test_operations_keep_long_text_but_live_schema_and_style_limits_are_independent(store):
    card = store.character()
    snapshot = copy.deepcopy(card)
    assert OperationReply(spoken_text=LONG_TEXT).spoken_text == LONG_TEXT
    spaced = " \n鱼鱼 ~\n "
    assert OperationReply(spoken_text=spaced).spoken_text == spaced
    assert validate_operation_text(spaced) == spaced
    assert Reply(spoken_text=spaced).spoken_text == spaced.strip()
    with pytest.raises(ValueError):
        Reply(spoken_text=LONG_TEXT)
    for mode in ["comment_draft", "direct_message"]:
        payload = build_messages(card, {"event_id": "source", "text": "聊一聊"}, {}, mode)
        assert "max_chars" not in payload[0]["content"] and "min_chars" not in payload[0]["content"]
        assert "按当前交流自然决定篇幅" in payload[-1]["content"]
    live = build_messages(card, {"event_id": "source", "text": "直播"}, {}, "live")
    assert "max_chars" not in live[0]["content"]
    assert "按当前交流自然决定篇幅" not in "\n".join(m["content"] for m in live)
    assert card == snapshot
    assert not operation_output_diagnostics("哈哈" * 3000)["needs_review"]
    repeated = (("这是同一整段意外循环的输出。" * 5) + "\n") * 80
    assert operation_output_diagnostics(repeated)["needs_review"]
    assert validate_operation_text(repeated) == repeated  # Review signal, not an OC rejection.
    loop = "车斗里的人一直望着前面，后座还空着，像是刚赶完一趟。" * 30
    assert operation_output_diagnostics(loop)["needs_review"]
    assert validate_operation_text(loop) == loop
    assert not operation_output_diagnostics(LONG_TEXT)["needs_review"]
    with pytest.raises(ValueError, match="256KiB"):
        validate_operation_text("鲸" * (MAX_OPERATION_TEXT_BYTES // 3 + 1))


async def test_omni_operation_generation_uses_explicit_budget_and_no_text_maxlength(providers):
    provider, requests = await providers(
        content=json.dumps({"spoken_text": LONG_TEXT, "reply_to": ["source"]}), thinking=True, context_source="model_card"
    )
    provider.config["operations_max_tokens"] = 3000
    provider.config["structured_output"] = "json_schema"
    live_budget = provider.config["max_tokens"]
    reply = await provider.generate_operation([{"role": "user", "content": "交流"}], {}, "source")
    assert reply.spoken_text == LONG_TEXT
    body = json.loads(requests[-1].content)
    assert body["max_tokens"] == 3000 and provider.config["max_tokens"] == live_budget
    schema = body["response_format"]["json_schema"]["schema"]
    assert "maxLength" not in schema["properties"]["spoken_text"]
    assert schema["properties"]["reply_to"]["items"]["enum"] == ["source"]
    assert body["chat_template_kwargs"]["enable_thinking"] is True
    with pytest.raises(ValueError, match="角色JSON"):
        await provider.generate([{"role": "user", "content": "直播"}], {}, "source")


async def test_length_finish_preserves_diagnostic_and_never_becomes_an_operation_reply(providers):
    provider, _ = await providers(finish="length", content='{"spoken_text":"未完成')
    provider.config["operations_max_tokens"] = 3000
    with pytest.raises(ValueError, match="finish_reason=length"):
        await provider.generate_operation([{"role": "user", "content": "交流"}], {}, "source")
    assert provider.last_finish_reason == "length" and provider.last_content_characters > 0


async def test_long_browsing_candidate_enters_review_without_rewrite_or_style_cap(browsing):
    original = browsing.runtime.operation_llm.generate_json
    responses = []

    async def generate(messages, schema, *, max_tokens):
        value = await original(messages, schema, max_tokens=max_tokens)
        if schema["title"] == "ResponseDecision":
            assert all(
                "maxLength" not in branch["properties"]["text"]
                for branch in schema["oneOf"]
                if branch["properties"]["action"]["enum"] == ["reply_public"]
            )
            assert "max_chars" not in messages[0]["content"]
            value["text"] = LONG_TEXT
            responses.append(value)
        return value

    browsing.runtime.operation_llm.generate_json = generate
    browsing.store.set("browsing_policy", browsing.policy() | {"public_max_chars": 20})
    row = await browsing_finished(browsing, preview=True)
    intent = browsing.intents()[0]
    assert row["status"] == "completed" and intent["text"] == LONG_TEXT
    assert intent["status"] == "pending_review" and len(responses) == 1
    assert browsing.review(intent["id"], "approve")["text"] == LONG_TEXT
    assert "public_max_chars" not in browsing.policy()
    assert not browsing.adapter.sent


async def test_comment_and_private_drafts_keep_long_text_for_review(comments, messages):
    async def generate(*args, **kwargs):
        return OperationReply(spoken_text=LONG_TEXT)

    comments.runtime.operation_llm.generate = generate
    row = await draft(comments, comments.store)
    assert row["status"] == "pending_review" and row["text"] == LONG_TEXT
    assert comments.review(row["id"], "approve")["text"] == LONG_TEXT
    identity = messages.enqueue("message", incoming(messages))
    message = await finished(messages, identity)
    assert message["status"] == "pending_review" and message["text"] == LONG_TEXT
    assert messages.review(identity, "approve")["text"] == LONG_TEXT
    assert not comments.account.adapter.sent and not messages.adapter.sent


async def test_dynamic_keeps_long_body_and_uses_shared_operations_budget(service):
    public_memory(service)
    previous = service.runtime.operation_llm.generate_json
    budgets = []

    async def generate(messages, schema, *, max_tokens):
        value = await previous(messages, schema, max_tokens=max_tokens)
        if schema.get("properties", {}).get("content"):
            assert "maxLength" not in schema["properties"]["content"]
            value["content"] = LONG_TEXT
            budgets.append(max_tokens)
        return value

    service.runtime.operation_llm.generate_json = generate
    service.settings.data["omni"]["operations_max_tokens"] = 16384
    result = await service.evaluate(manual=True)
    assert result["status"] == "pending_review" and result["content"] == LONG_TEXT
    assert budgets == [16384] and not service.sent


async def test_actual_platform_length_rejection_is_not_a_local_short_limit(adapter_factory):
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"code": 0, "data": {"aid": 42, "bvid": "BV1d8pU6xEZX"}})
        assert parse_qs(request.content.decode())["message"] == [LONG_TEXT]
        return httpx.Response(200, json={"code": 12025, "message": "评论超过平台长度限制"})

    adapter = await adapter_factory(handle, {"sessdata": "fixture", "csrf": "fixture"})
    with pytest.raises(ValueError, match="长度"):
        await adapter.publish("BV1d8pU6xEZX", "11", LONG_TEXT)
    assert len([r for r in requests if r.method == "POST"]) == 1


async def test_high_explicit_budgets_are_visible_without_changing_live_budget(settings, monkeypatch):
    live = settings.data["omni"]["max_tokens"]
    data, *_ = proposal(settings, {"omni": {"operations_max_tokens": 32768}})
    assert data["omni"]["operations_max_tokens"] == 32768 and data["omni"]["max_tokens"] == live
    assert settings.data["omni"]["operations_max_tokens"] == 8192
    assert BrowsingPolicy(decision_max_tokens=32768).decision_max_tokens == 32768
    assert VideoVisionConfig(model="omni", max_output_tokens=32768).max_output_tokens == 32768
    def registry(request):
        assert request.method == "GET" and request.url.path.endswith("/models")
        return httpx.Response(200, json={"data": [{"id": settings.video_config["model"], "max_model_len": 4096}]})

    monkeypatch.setattr("tuber_studio.infra.inference.http_api.inference_transport", lambda _: httpx.MockTransport(registry))
    vision = ApiVideoEvidenceProvider(None, settings.video_config | {"max_output_tokens": 32768})
    try:
        with pytest.raises(VideoVisionAdmissionRequired, match="输出预算"):
            await vision._runtime_properties()
    finally:
        await vision.close()


def test_public_mention_request_normalizes_missing_at_prefix():
    from tuber_studio.core.models import PublicMentionRequest

    mention = PublicMentionRequest(label="大肥鱼", account="100")
    assert mention.label == "@大肥鱼"
    assert PublicMentionRequest(label="@小鲸鱼", account="100").label == "@小鲸鱼"
