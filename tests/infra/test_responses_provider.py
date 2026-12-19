import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

from tuber_studio.core.config import Settings
from tuber_studio.core.errors import ContextWindowExceeded
from tuber_studio.core.meter import GenerationMeter
from tuber_studio.core.validation import endpoint
from tuber_studio.infra.inference.http_api import (
    InferenceBudgetExceeded,
    InferenceQueueBusy,
    response_json,
)
from tuber_studio.infra.inference.providers import read_chat_stream
from tuber_studio.infra.inference.reasoning import effort_scope
from tuber_studio.infra.inference.responses_provider import ResponsesClient, thinking_budget
from tuber_studio.operations.kernel.models import BrowsingPolicy

TOOL = {"type": "function", "name": "lookup", "description": "Read the status of a ticket.",
        "parameters": {"type": "object", "properties": {"ticket": {"type": "string"}}, "required": ["ticket"],
                       "additionalProperties": False}}


def call_item(call_id, ticket):
    return {"type": "function_call", "id": "item_" + call_id, "call_id": call_id,
            "name": "lookup", "arguments": json.dumps({"ticket": ticket})}


def completed(output):
    return {"id": "resp_first", "status": "completed", "output": output}


async def test_responses_meter_snapshots_mutable_history_and_tool_definitions(runtime, monkeypatch):
    calls = []
    items = [{"type": "function_call_output", "call_id": "a", "output": "ok"}]
    tool = TOOL | {"description": "read"}

    async def serve(client, method, path, *, payload):
        count = len(payload["input"][0]["output"]) + len(payload["tools"][0]["description"])
        calls.append((path, count))
        if path == "responses/prompt_tokens":
            if count == 11:
                items[0]["output"] = "changed during measurement"
            return {"count": count}
        return completed([{"type": "message", "content": [{"type": "output_text", "text": "done"}]}]) | {
            "usage": {"input_tokens": count, "output_tokens": 1}
        }

    monkeypatch.setattr("tuber_studio.infra.inference.responses_provider.response_json", serve)
    row, _ = runtime.browsing_repository.create_round(
        "responses-snapshot", runtime.character, BrowsingPolicy().model_dump(), 0, True
    )
    options = {"tools": [tool], "previous_response_id": "resp_first"}
    async with ResponsesClient({"base_url": "https://api.example/llm/v1", "model": "worker"}) as client:
        assert await client.count_input_tokens(items, **options) == 6
        items[0]["output"] = "longer"
        assert await client.count_input_tokens(items, **options) == 10
        assert await client.count_input_tokens(items, **options) == 10
        tool["description"] = "fetch"
        with GenerationMeter(runtime.browsing_repository, row["id"]):
            assert (await client.create(items, **options)).text == "done"
    assert calls == [
        ("responses/prompt_tokens", 6), ("responses/prompt_tokens", 10),
        ("responses/prompt_tokens", 11), ("responses", 11),
    ]
    budget = runtime.browsing_repository.round(row["id"])["budget"]
    assert (budget["model_calls"], budget["input_tokens"], budget["output_tokens"]) == (1, 11, 1)


async def test_settings_responses_discovers_effort_once_across_counts_tools_and_clients(settings, monkeypatch):
    requests = []
    settings.data["omni"].update(base_url="https://api.test/v1", context_source="model_card", responses_model="worker")

    def serve(request):
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content) if request.content else {}
        requests.append((path, body))
        if path == "models":
            return httpx.Response(200, json={"data": [
                {"id": "other", "reasoning_efforts": []},
                {"id": "worker", "max_model_len": 65536, "reasoning_efforts": ["medium", "high"]},
            ]})
        if path == "prompt_tokens":
            return httpx.Response(200, json={"count": 10 if body["reasoning"]["effort"] == "medium" else 12})
        return httpx.Response(200, json=completed(
            [call_item("first", "A")] if body["tools"] else
            [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]
        ))

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**(kw | {"transport": httpx.MockTransport(serve)})))
    async with ResponsesClient.from_settings(settings) as client:
        turn = await client.create("first", tools=[TOOL])
        assert (await client.submit_results(turn, {"first": "ok"})).text == "ok"
        assert await client.context_window() == 65536
        assert await client.reasoning_levels() == ("medium", "high")
    async with ResponsesClient.from_settings(settings) as client:
        with effort_scope("medium"):
            assert await client.count_input_tokens("same") == 10
            await client.create("same")
        assert await client.count_input_tokens("same") == 12
        await client.create("same", thinking=False)
    assert [path for path, _ in requests] == [
        "models", "responses", "responses", "prompt_tokens", "responses", "prompt_tokens", "responses"
    ]
    assert [body["reasoning"]["effort"] for _, body in requests[1:-1]] == ["high", "high", "medium", "medium", "high"]
    assert requests[3][1] == requests[4][1]
    disabled = requests[-1][1]
    assert disabled["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning" not in disabled and "thinking_token_budget" not in disabled
    settings.data["omni"]["responses_model"] = "other"
    async with ResponsesClient.from_settings(settings) as client:
        await client.create("legacy")
    assert requests[-2][0] == "models"
    assert requests[-1][1]["chat_template_kwargs"] == {"enable_thinking": True}
    assert "reasoning" not in requests[-1][1]


async def test_real_http_roundtrip_uses_scoped_key_budget_and_all_call_ids(settings):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), payload))
            output = ([call_item("call_a", "A"), call_item("call_b", "B")] if len(requests) == 1 else
                      [{"type": "message", "content": [{"type": "output_text", "text": "核对完毕"}]}])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(completed(output)).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            settings.data["omni"].update(base_url=f"http://127.0.0.1:{server.server_port}/service/v1",
                                         responses_model="local-worker",
                                         responses_options={"max_output_tokens": 768})
            settings.save_public(settings.data)
            settings.save_keys({"omni": "worker-key"})
            async with ResponsesClient.from_settings(Settings(runtime=settings.runtime)) as client:
                first = await client.create("Read both tickets", tools=[TOOL])
                assert [(call.call_id, call.name, call.arguments) for call in first.calls] == [
                    ("call_a", "lookup", {"ticket": "A"}), ("call_b", "lookup", {"ticket": "B"})]
                for invalid in ({"call_a": "ok"}, {"item_call_a": "ok", "call_b": "ok"}):
                    with pytest.raises(ValueError, match="call_id"):
                        await client.submit_results(first, invalid)
                result = await client.submit_results(first, {"call_b": "blocked", "call_a": {"ok": True}},
                                                     tools=[TOOL], instructions="总结", max_output_tokens=128)
                assert not result.calls and result.text == "核对完毕"
        finally:
            server.shutdown()
            worker.join()
    initial, follow = [payload for _, _, payload in requests]
    assert all((path, auth) == ("/service/llm/v1/responses", "Bearer worker-key") for path, auth, _ in requests)
    assert initial == {"input": "Read both tickets", "tools": [TOOL], "model": "local-worker",
                       "max_output_tokens": 768, "store": True, "thinking_token_budget": 192,
                       "chat_template_kwargs": {"enable_thinking": True}}
    assert follow == initial | {"input": [{"type": "function_call_output", "call_id": "call_a", "output": '{"ok": true}'},
                                         {"type": "function_call_output", "call_id": "call_b", "output": "blocked"}],
                                "instructions": "总结", "previous_response_id": "resp_first", "max_output_tokens": 128,
                                "thinking_token_budget": 32}


@pytest.mark.parametrize("response", [
    completed([call_item("same", "A"), call_item("same", "B")]),
    completed([call_item("id", "A") | {"name": "unlisted"}]),
    completed([call_item("id", "A") | {"arguments": "[]"}]),
    completed([call_item("id", "A")]) | {"status": "incomplete"},
])
async def test_invalid_turn_exposes_no_executable_call(response, monkeypatch):
    async def transport(*args, **kwargs):
        return response

    monkeypatch.setattr("tuber_studio.infra.inference.responses_provider.response_json", transport)
    async with ResponsesClient({"base_url": "https://api.example/llm/v1", "model": "worker"}) as client:
        with pytest.raises(ValueError):
            await client.create("read", tools=[TOOL])


async def test_incomplete_budget_is_reported_even_with_a_partial_function_call(monkeypatch):
    async def transport(*args, **kwargs):
        return completed([call_item("partial", "A")]) | {
            "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}

    monkeypatch.setattr("tuber_studio.infra.inference.responses_provider.response_json", transport)
    async with ResponsesClient({"base_url": "https://api.example/llm/v1", "model": "worker"}) as client:
        with pytest.raises(InferenceBudgetExceeded, match="317 token"):
            await client.create("read", tools=[TOOL], max_output_tokens=317)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,code,kind", [
    (429, "gateway_busy", InferenceQueueBusy), (429, "quota_exhausted", httpx.HTTPStatusError),
    (400, "request_budget_exceeded", InferenceBudgetExceeded), (400, "context_length_exceeded", ContextWindowExceeded),
    (401, "bad_credentials", httpx.HTTPStatusError), (404, "response_not_found", httpx.HTTPStatusError),
    (504, "response_upstream_unavailable", httpx.HTTPStatusError),
])
async def test_http_and_stream_share_gateway_errors(stream, status, code, kind):
    def upstream(request):
        return httpx.Response(status, json={"error": {"code": code}}, headers={"Retry-After": "45"})

    async with httpx.AsyncClient(base_url="https://alternate.example/v1", transport=httpx.MockTransport(upstream)) as client:
        with pytest.raises(kind) as caught:
            if stream:
                async with client.stream("POST", "chat/completions") as response:
                    await read_chat_stream(response, None)
            else:
                await response_json(client, "POST", "responses")
    if kind is InferenceQueueBusy:
        assert caught.value.retry_after == 45
    if kind is httpx.HTTPStatusError:
        assert caught.value.response.status_code == status


def test_explicit_internal_service_name_does_not_allow_unrelated_http(monkeypatch):
    monkeypatch.setenv("OMNI_GATEWAY_URL", "http://my-workstation:8000")
    assert endpoint("http://my-workstation:8000/v1") == "http://my-workstation:8000/v1"
    for url in ("http://my-workstation:9000/v1", "http://my-workstation.example:8000/v1"):
        with pytest.raises(ValueError, match="HTTPS"):
            endpoint(url)


async def test_responses_client_forwards_explicit_temperature_only(monkeypatch):
    payloads = []

    async def transport(client, method, path, *, payload=None):
        payloads.append(payload)
        return completed([call_item("t1", "A")])

    monkeypatch.setattr("tuber_studio.infra.inference.responses_provider.response_json", transport)
    async with ResponsesClient({"base_url": "https://api.example/llm/v1", "model": "worker"}) as client:
        await client.create("default temp", tools=[TOOL])
        await client.create("zero temp", tools=[TOOL], temperature=0.0)
    assert "temperature" not in payloads[0]
    assert payloads[1]["temperature"] == 0.0


async def test_thinking_budget_scales_up_to_2048_preserving_half_output_and_overrides(monkeypatch):
    assert thinking_budget(8192) == 2048
    assert thinking_budget(4096) == 2048
    assert thinking_budget(2048) == 1024
    assert thinking_budget(1024) == 512
    assert thinking_budget(768) == 192
    assert thinking_budget(128) == 32
    assert thinking_budget(1) == 0

    payloads = []

    async def transport(client, method, path, *, payload=None):
        payloads.append(payload)
        return completed([call_item("tb", "A")])

    monkeypatch.setattr("tuber_studio.infra.inference.responses_provider.response_json", transport)
    async with ResponsesClient({"base_url": "https://api.example/llm/v1", "model": "worker"}) as client:
        await client.create("default 8k", tools=[TOOL], max_output_tokens=8192)
        await client.create("explicit small", tools=[TOOL], max_output_tokens=640, thinking_budget_tokens=160)
        await client.create("explicit mid", tools=[TOOL], max_output_tokens=8192, thinking_budget_tokens=1500)
        await client.create("oversized override", tools=[TOOL], max_output_tokens=8192, thinking_budget_tokens=6000)
    assert payloads[0]["thinking_token_budget"] == 2048
    assert payloads[1]["thinking_token_budget"] == 160
    assert payloads[2]["thinking_token_budget"] == 1500
    assert payloads[3]["thinking_token_budget"] == 2048


@pytest.mark.skipif(os.getenv("TUBER_TEST_LIVE_RESPONSES") != "1", reason="explicit workstation test only")
async def test_workstation_function_roundtrip():
    config = {"base_url": os.environ["OMNI_GATEWAY_URL"].rstrip("/") + "/llm/v1",
              "model": os.getenv("OMNI_LLM_MODEL_ALIAS", "llm-default")}
    key = os.getenv("OMNI_STUDIO_TOKEN") or Path(os.environ["OMNI_GATEWAY_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    async with ResponsesClient(config, key) as client:
        first = await client.create("Look up ticket T-57.", tools=[TOOL], tool_choice={"type": "function", "name": "lookup"})
        assert len(first.calls) == 1 and first.calls[0].arguments == {"ticket": "T-57"}
        result = await client.submit_results(first, {first.calls[0].call_id: "READY-5738"}, tools=[TOOL],
                                             tool_choice="none", instructions="Repeat the returned status code exactly.")
        assert not result.calls and "READY-5738" in result.text
