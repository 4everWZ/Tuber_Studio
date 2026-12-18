"""Exercise terminal submissions and native checkpoints at the Responses transport boundary."""

import json
from types import SimpleNamespace

import httpx
import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.inference.responses_provider import ResponsesClient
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
        reply = {
            "id": f"turn-{len(wire.generated)}",
            "status": "completed",
            "usage": {"input_tokens": 300, "output_tokens": 35},
            **wire.replies.pop(0),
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
    gateway.replies.append({"output": [_call("search_web", query="纸船折法"), _draft(text)]})
    decision = await service.evaluate()
    post = service._post(decision["post_id"])
    assert post["status"] == "pending_review" and post["content"] == text
    assert "终稿提交与其他工具同轮返回" in post["error"]
    (request,) = gateway.generated
    assert request["parallel_tool_calls"] is False
    assert request in gateway.measured


async def test_capacity_resume_reuses_settled_tool_and_retries_only_incomplete_turn(
    browsing, gateway, monkeypatch
):
    searches = []

    async def search(_settings, query):
        searches.append(query)
        return [{"url": "https://example.org/paper", "title": "折纸", "snippet": "折两下。"}]

    monkeypatch.setattr("tuber_studio.operations.kernel.tools.search_public_web", search)
    caption = "我折了五只船，最大的那只偏偏最先沉底。"
    gateway.replies.extend(
        [
            {"output": [_call("search_web", query="纸船折法")]},
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [_draft("网关截断的半稿")],
            },
            {"output": [_draft(caption)]},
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
