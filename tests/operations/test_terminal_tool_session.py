"""Exercise terminal submissions and native checkpoints at the Responses transport boundary."""

import json
from types import SimpleNamespace

import httpx
import pytest

from tests.support.fake_providers import responses_wire_call
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.operations.kernel.l2_bridge import ContextNode, create_context_tree
from tuber_studio.operations.kernel.session import run_tool_session
from tuber_studio.operations.kernel.tools import OperationToolSession


def _call(name, **arguments):
    return {
        "type": "function_call",
        "call_id": f"call-{name}",
        "name": name,
        "arguments": json.dumps(arguments),
    }


def _draft(text):
    return _call("submit_dynamic_draft", content=text, sources=[], invitations=[])


@pytest.fixture
async def gateway(browsing, monkeypatch):
    wire = SimpleNamespace(measured=[], generated=[], replies=[])

    def respond(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        body = json.loads(request.content)
        if request.url.path.endswith("/responses/prompt_tokens"):
            wire.measured.append(body)
            return httpx.Response(200, json={"count": 300})
        assert request.url.path.endswith("/responses")
        wire.generated.append(body)
        scripted = wire.replies.pop(0)
        reply = {
            "id": f"turn-{len(wire.generated)}",
            "status": "completed",
            "usage": {"input_tokens": 300, "output_tokens": 35},
            **(scripted(body) if callable(scripted) else scripted),
        }
        if reply["status"] == "incomplete":
            reply["usage"]["output_tokens"] = body["max_output_tokens"]
        return httpx.Response(200, json=reply)

    async with ResponsesClient(browsing.settings.responses_config, "test-key") as client:
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url="http://offline.invalid/v1/", transport=httpx.MockTransport(respond)
        )
        monkeypatch.setattr(browsing.runtime, "operation_responses", client, raising=False)
        yield wire


async def test_ordinary_session_preserves_tool_parallelism_default(browsing, gateway):
    tree = create_context_tree(
        ContextNode(node_id="root", kind="base", messages=({"role": "system", "content": "对话"},))
    )
    branch = tree.add_node(
        ContextNode(
            node_id="thread",
            kind="branch",
            parent_id=tree.root_id,
            messages=({"role": "user", "content": "今天有风吗？"},),
        )
    )
    gateway.replies.append({"output": [_call("skip_reply", reason="defer", explanation="等看过再说。")]})
    result = await run_tool_session(
        browsing.runtime,
        tree,
        branch.node_id,
        OperationToolSession(channel="browsing", character=browsing.runtime.character, account_id="100"),
        tool_names=("skip_reply", "search_web"),
    )
    assert result.action == "skip"
    (request,) = gateway.generated
    assert "parallel_tool_calls" not in request
    assert request in gateway.measured


def _discussion(browsing):
    service = browsing.dynamics
    service.account.display_account_id = lambda: "100"
    observe_thread(
        service.store, {"account_id": "100", "character_id": service._character()["id"], "round_id": "read"},
        "BV00TEST1234", [{"comment_id": "42", "user_id": "20", "username": "小林", "text": "尾巴像小扇子"}],
        via="test",
    )
    return service


def _choose(name, **arguments):
    return _call("choose_action", action={"name": name, "arguments": arguments})


async def test_required_action_uses_named_choice_and_restores_receipt_before_measuring(browsing, gateway, monkeypatch):
    service = _discussion(browsing)
    searches = []

    async def search(query):
        searches.append(query)
        return ["https://example.org/fan"]

    async def read(url, *, allow_url=None):
        return {"url": url, "title": "纸扇", "excerpt": "折纸"}

    monkeypatch.setattr("tuber_studio.operations.kernel.tools.search_public_web", search)
    monkeypatch.setattr("tuber_studio.operations.kernel.tools.fetch_excerpt", read)
    caption = "这把小扇子好像有点漏风。"
    submission = _choose("submit_dynamic_draft", content=caption, sources=[{
        "source_id": "comment:BV00TEST1234:42:42", "source_excerpt": "尾巴像小扇子", "caption_excerpt": "小扇子",
    }])
    gateway.replies.extend([
        {"output": [_choose("search_web", query="纸扇")]},
        {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [submission]},
        {"output": [submission]},
    ])
    saved = await service.evaluate(manual=True)
    assert saved["status"] == "checkpoint" and not service.list_posts(), saved
    resumed = await service.resume_continuation(f"generation:{saved['id']}", saved["continuation"]["id"])
    post = service._post(resumed["decision"]["post_id"])
    assert not post["error"] and post["content"] == caption and len(post["outgoing_links"]) == 1
    assert searches == ["纸扇"] and post["status"] == "pending_review"
    first, second, retry = gateway.generated
    assert first in gateway.measured and retry in gateway.measured and second == retry
    definition, = first["tools"]
    assert first["tool_choice"] == {"type": "function", "name": definition["name"]} and not first["parallel_tool_calls"]
    choices = definition["parameters"]["properties"]["action"]["anyOf"]
    names = {item["properties"]["name"]["enum"][0] for item in choices}
    assert names == {"submit_dynamic_draft", "skip_reply", "recall_history", "search_web", "save_memory"}
    prior, = [item for item in retry["input"] if item.get("type") == "function_call"]
    assert prior["name"] == "choose_action"
    assert json.loads(prior["arguments"]) == {"action": {"name": "search_web", "arguments": {"query": "纸扇"}}}
    assert any(item.get("type") == "function_call_output" and item["call_id"] == prior["call_id"]
               for item in retry["input"])


@pytest.mark.parametrize("output", [
    [_choose("unknown")],
    [_call("choose_action", action={"name": "search_web", "arguments": []})],
    [_choose("search_web", query="纸扇"), _choose("skip_reply", reason="defer") | {"call_id": "other"}],
])
async def test_required_choice_never_executes_an_invalid_or_ambiguous_action(browsing, gateway, monkeypatch, output):
    service = _discussion(browsing)
    monkeypatch.setattr(OperationToolSession, "execute", lambda *_: pytest.fail("invalid action reached executor"))
    gateway.replies.append({"output": output})
    result = await service.evaluate(manual=True)
    assert result["action"] == "error" and not service.list_posts()


async def test_even_a_broken_named_choice_keeps_the_terminal_draft_out_of_the_queue(browsing, gateway, monkeypatch):
    service = _discussion(browsing)
    monkeypatch.setattr(OperationToolSession, "execute", lambda *_: pytest.fail("mixed action executed"))
    caption = "这尾巴像小扇子。"
    gateway.replies.append({"output": [
        _choose("search_web", query="纸扇"),
        _choose("submit_dynamic_draft", content=caption, sources=[]) | {"call_id": "end"},
    ]})
    decision = await service.evaluate(manual=True)
    post = service._post(decision["post_id"])
    assert post["status"] == "pending_review" and post["content"] == caption
    assert "终稿提交与其他工具同轮返回" in post["error"]


async def test_mixed_terminal_response_preserves_draft_without_running_sibling_tool(
    browsing, gateway, monkeypatch
):
    service = browsing.dynamics
    service.account.display_account_id = lambda: "100"
    service.account.credentials = {"sessdata": "test", "csrf": "test"}
    service.operations.configure({"enabled": True}, account_id="100", character=service._character())
    await service.set_policy({"enabled": True, "auto_publish": True})
    monkeypatch.setattr(OperationToolSession, "execute", lambda *_: pytest.fail("unexpected sibling tool"))
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *_: pytest.fail("unexpected automatic send"))
    text = "小纸船在水面转了三圈，又回到了起点。"
    gateway.replies.extend([
        {"output": [_choose(
            "decide_dynamic_editorial",
            decision="draft",
            reason="想写小纸船打转的瞬间",
            source_ids=[],
            angle="小纸船在水面转圈回到起点",
            opening_approach="daily_moment",
            next_evaluation_seconds=1800,
        )]},
        lambda body: {"output": [responses_wire_call(body, "search_web", query="纸船折法"),
                                 responses_wire_call(body, "submit_dynamic_draft", content=text, sources=[], invitations=[])]},
    ])
    decision = await service.evaluate()
    post = service._post(decision["post_id"])
    assert post["status"] == "pending_review" and post["content"] == text
    assert "终稿提交与其他工具同轮返回" in post["error"]
    stage1, request = gateway.generated
    assert stage1["parallel_tool_calls"] is False and request["parallel_tool_calls"] is False
    assert stage1 in gateway.measured and request in gateway.measured


async def test_capacity_resume_reuses_settled_tool_and_retries_only_incomplete_turn(
    browsing, gateway, monkeypatch
):
    searches = []

    async def search(query):
        searches.append(query)
        return ["https://example.org/paper"]

    async def read(url, *, allow_url=None):
        return {"url": url, "title": "折纸", "excerpt": "折两下。"}

    monkeypatch.setattr("tuber_studio.operations.kernel.tools.search_public_web", search)
    monkeypatch.setattr("tuber_studio.operations.kernel.tools.fetch_excerpt", read)
    caption = "我折了五只船，最大的那只偏偏最先沉底。"
    gateway.replies.extend(
        [
            lambda body: {"output": [responses_wire_call(body, "search_web", query="纸船折法")]},
            lambda body: {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [responses_wire_call(body, "submit_dynamic_draft", content="网关截断的半稿", sources=[], invitations=[])],
            },
            lambda body: {"output": [responses_wire_call(body, "submit_dynamic_draft", content=caption, sources=[], invitations=[])]},
        ]
    )
    service = browsing.dynamics
    saved = await service.evaluate(manual=True)
    assert saved["status"] == "checkpoint" and not service.list_posts()
    continuation = saved["continuation"]
    assert continuation["feedback"]["kind"] == "capacity" and continuation["can_resume"]
    resumed = await service.resume_continuation(f"generation:{saved['id']}", continuation["id"])
    assert resumed["decision"]["id"] == saved["id"]
    (post,) = service.list_posts()
    assert post["status"] == "pending_review" and post["content"] == caption
    assert searches == ["纸船折法"]
    first, interrupted, retried = gateway.generated
    assert interrupted == retried
    assert any(item.get("call_id") == "call-search_web" for item in retried["input"])
    assert all(request["parallel_tool_calls"] is False for request in gateway.generated)
    assert first in gateway.measured and retried in gateway.measured
