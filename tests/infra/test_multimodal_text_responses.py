"""Tests for L1 multimodal text routing via Responses API."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tuber_studio.core.errors import ContextWindowExceeded
from tuber_studio.core.meter import GenerationMeter
from tuber_studio.core.turns import operation_ticket
from tuber_studio.infra.inference.api_providers import (
    APIProvider,
    _has_image_parts,
    create_chat_llm,
    create_llm,
)
from tuber_studio.infra.inference.responses_provider import (
    IncompleteResponseOutput,
    count_image_prompt_tokens,
    generate_image_text,
)
from tuber_studio.infra.inference.video_vision import ApiVideoEvidenceProvider
from tuber_studio.live.scene import LiveScene
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.operations.kernel.turns import OperationTurns

TINY_PNG_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7Z0XcAAAAASUVORK5CYII="
)


def _multimodal_messages(prompt: str = "看看这张图里有什么？") -> list[dict]:
    return [
        {"role": "system", "content": "你是大肥鱼。"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": TINY_PNG_URI}},
            ],
        },
    ]


def test_has_image_parts_detects_only_image_messages():
    assert _has_image_parts(_multimodal_messages()) is True
    assert _has_image_parts([{"role": "user", "content": [{"type": "text", "text": "only text"}]}]) is False
    assert _has_image_parts([{"role": "user", "content": "plain string"}]) is False


def _sse_bytes(events: list[tuple[str, dict]]) -> bytes:
    lines: list[str] = []
    for event_name, data in events:
        lines.append(f"event: {event_name}")
        lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
        lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


async def test_api_provider_routes_multimodal_count_and_text_to_responses(settings, monkeypatch):
    requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, path, body))
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llm-default", "max_model_len": 40960}]})
        if path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 321})
        if path.endswith("/responses"):
            if body and body.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream; charset=utf-8"},
                    content=_sse_bytes(
                        [
                            ("response.created", {"type": "response.created", "response": {"id": "resp_mm_1"}}),
                            (
                                "response.output_text.delta",
                                {"type": "response.output_text.delta", "delta": "看到一条"},
                            ),
                            (
                                "response.output_text.delta",
                                {"type": "response.output_text.delta", "delta": "蓝色小鲸鱼啦！"},
                            ),
                            (
                                "response.completed",
                                {
                                    "type": "response.completed",
                                    "response": {
                                        "id": "resp_mm_1",
                                        "status": "completed",
                                        "output": [
                                            {
                                                "type": "message",
                                                "status": "completed",
                                                "role": "assistant",
                                                "content": [{"type": "output_text", "text": "看到一条蓝色小鲸鱼啦！"}],
                                            }
                                        ],
                                        "usage": {"input_tokens": 321, "output_tokens": 12, "total_tokens": 333},
                                    },
                                },
                            ),
                        ]
                    ),
                )
            return httpx.Response(
                200,
                json={
                    "id": "resp_mm_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "看到一条蓝色小鲸鱼啦！"}],
                        }
                    ],
                    "usage": {"input_tokens": 321, "output_tokens": 12, "total_tokens": 333},
                },
            )
        raise AssertionError(f"Unexpected path {path}")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**(kwargs | {"transport": httpx.MockTransport(handler)})),
    )

    provider = APIProvider(
        settings.data["omni"]
        | {
            "base_url": "https://api.test/llm/v1",
            "model": "llm-default",
            "context_source": "model_card",
            "prompt_token_endpoint": True,
            "enable_thinking": False,
        }
    )
    messages = _multimodal_messages()
    stages: list[str] = []
    chunks: list[str] = []
    try:
        count1 = await provider.count_tokens(messages)
        count2 = await provider.count_tokens(messages)
        assert count1 == 321 and count2 == 321

        text = await provider.generate_text(
            messages,
            max_tokens=512,
            on_stage=stages.append,
            on_content=chunks.append,
            temperature=0.3,
        )
        assert text == "看到一条蓝色小鲸鱼啦！"
        assert stages == ["generating"]
        assert chunks == ["看到一条", "蓝色小鲸鱼啦！"]
        assert provider.last_finish_reason == "stop"
        assert provider.last_content == "看到一条蓝色小鲸鱼啦！"
        assert provider.last_content_characters == len("看到一条蓝色小鲸鱼啦！")
        assert provider.last_usage == {"prompt_tokens": 321, "completion_tokens": 12}

        chunks.clear()
        streamed = await provider.generate_text_stream(
            messages,
            max_tokens=256,
            on_stage=stages.append,
            on_content=chunks.append,
        )
        assert streamed == "看到一条蓝色小鲸鱼啦！"
        assert chunks == ["看到一条", "蓝色小鲸鱼啦！"]
        assert requests[-1][2] is not None and requests[-1][2]["stream"] is True
    finally:
        await provider.close()

    paths = [path.rsplit("/llm/v1/", 1)[-1] for _, path, _ in requests]
    assert "chat/completions" not in paths
    assert "chat/prompt_tokens" not in paths
    assert paths == ["models", "responses/prompt_tokens", "responses", "responses"]

    prompt_token_payload = requests[1][2]
    assert prompt_token_payload is not None
    assert prompt_token_payload["model"] == "llm-default"
    assert prompt_token_payload["store"] is False
    assert prompt_token_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert prompt_token_payload["input"][1]["content"] == [
        {"type": "input_text", "text": "看看这张图里有什么？"},
        {"type": "input_image", "image_url": TINY_PNG_URI, "detail": "auto"},
    ]

    resp_payload = requests[2][2]
    assert resp_payload is not None
    assert resp_payload["store"] is False
    assert resp_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_token_budget" not in resp_payload
    assert resp_payload["temperature"] == 0.3


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("background", [False, True])
async def test_multimodal_override_matches_preflight_and_metered_json(settings, runtime, enabled, background):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append((request.url.path.rsplit("/", 1)[-1], body))
        assert "/responses" in request.url.path
        if request.url.path.endswith("/prompt_tokens"):
            return httpx.Response(200, json={"count": 100 if body["chat_template_kwargs"]["enable_thinking"] else 80})
        return httpx.Response(200, json={
            "id": "resp_image", "status": "completed",
            "output": [{"type": "message", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": '{"ok":true}'}]}],
            "usage": {"input_tokens": 100 if enabled else 80, "output_tokens": 4},
        })

    provider = APIProvider(settings.data["omni"] | {
        "enable_thinking": not enabled, "context_source": "model_card",
        "prompt_token_endpoint": True, "thinking_token_limit": 13,
    }, background=background)
    provider.adopt_model_card({"max_model_len": 40960, "reasoning_efforts": ["low", "high"]})
    await provider.close()
    messages = _multimodal_messages()
    row, _ = runtime.browsing_repository.create_round(
        "image-meter", runtime.character, BrowsingPolicy().model_dump(), 0, True
    )
    async with httpx.AsyncClient(base_url="https://api.test/v1/", transport=httpx.MockTransport(handler)) as client:
        provider.client = client
        assert await provider.count_tokens(messages) == (80 if enabled else 100)
        await provider.generate_text(messages, max_tokens=128, enable_thinking=enabled)
        assert await provider.count_tokens(messages, enable_thinking=enabled) == (100 if enabled else 80)
        with GenerationMeter(runtime.browsing_repository, row["id"]):
            result = await provider.generate_json(
                messages, {"type": "object"}, max_tokens=128, enable_thinking=enabled
            )
    assert result == {"ok": True}
    assert [path for path, _ in calls] == [
        "prompt_tokens", "prompt_tokens", "responses", "prompt_tokens", "responses"
    ]
    assert calls[1][1]["input"] == calls[2][1]["input"]
    assert calls[3][1] == calls[4][1]
    for _, body in calls[1:]:
        assert body["chat_template_kwargs"] == {"enable_thinking": enabled}
        assert body.get("reasoning") == ({"effort": "high"} if enabled else None)
        if enabled and "max_output_tokens" in body:
            assert body["thinking_token_budget"] == 13
        else:
            assert "thinking_token_budget" not in body


async def test_foreground_image_json_stream_uses_rendered_schema_and_remaining_window(settings):
    requests, emitted = [], []
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    answer = '{"ok":true}'

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["text"]["format"]["schema"] == schema
        assert body["reasoning"] == {"effort": "high"}
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 3996})
        assert request.url.path.endswith("/responses") and body["stream"]
        completed = {
            "id": "reply", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
            "usage": {"input_tokens": 3996, "output_tokens": 6},
        }
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_bytes([
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": answer}),
            ("response.completed", {"type": "response.completed", "response": completed}),
        ]))

    provider = create_chat_llm(settings)
    provider.adopt_model_card({"max_model_len": 4096, "reasoning_efforts": ["high"]})
    await provider.close()
    async with httpx.AsyncClient(base_url="https://api.test/llm/v1/", transport=httpx.MockTransport(handler)) as client:
        provider.client = client
        result = await provider.generate_assistant_json(
            _multimodal_messages(), schema, max_tokens=512, on_content=emitted.append, temperature=0.4
        )
    assert result == {"ok": True} and emitted == [answer]
    assert requests[0]["input"] == requests[1]["input"]
    assert requests[1]["max_output_tokens"] == 100 and requests[1]["thinking_token_budget"] == 25
    assert requests[1]["temperature"] == 0.4
    assert provider.last_usage == {"prompt_tokens": 3996, "completion_tokens": 6}


async def test_omni_routes_images_to_metered_engine_before_generation_and_keeps_text_native(settings, monkeypatch):
    paths, clients = [], []
    settings.data["omni"].update(base_url="https://api.test/v1", model="voice", responses_model="vision")

    def handler(request):
        paths.append(request.url.path)
        image = request.url.path.startswith("/llm/")
        model = "vision" if image else "voice"
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{
                "id": model, "max_model_len": 8192 if image else 4096, "reasoning_efforts": ["high"] if image else []
            }]})
        body = json.loads(request.content)
        assert body["model"] == model
        if request.url.path.endswith("/prompt_tokens"):
            return httpx.Response(200, json={"count": 5000 if image else 100})
        if image:
            assert request.url.path == "/llm/v1/responses"
            assert body["reasoning"] == {"effort": "high"}
            return httpx.Response(200, json={
                "id": "reply", "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]}],
                "usage": {"input_tokens": 5000, "output_tokens": 7},
            })
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": "text"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5},
        })

    real = httpx.AsyncClient

    def client(**options):
        clients.append(real(**options, transport=httpx.MockTransport(handler)))
        return clients[-1]

    monkeypatch.setattr(httpx, "AsyncClient", client)
    provider = create_llm(settings)
    plain = [{"role": "user", "content": "hello"}]
    try:
        assert await provider.generate_text(plain, max_tokens=128) == "text"
        assert await provider.count_tokens(_multimodal_messages()) == 5000
        assert await provider.generate_text(_multimodal_messages(), max_tokens=128) == '{"ok":true}'
        assert await provider.generate_json(_multimodal_messages(), {"type": "object"}, max_tokens=128) == {"ok": True}
        assert provider.last_usage == {"prompt_tokens": 5000, "completion_tokens": 7}
        assert provider.capacity_window == 4096
        assert await provider.count_tokens(plain) == 100
    finally:
        await provider.close()
    assert len(clients) == 2 and all(c.is_closed for c in clients)
    assert paths == [
        "/v1/models", "/v1/chat/prompt_tokens", "/v1/chat/completions",
        "/llm/v1/models", "/llm/v1/responses/prompt_tokens", "/llm/v1/responses",
        "/llm/v1/responses/prompt_tokens", "/llm/v1/responses",
    ]


async def test_api_provider_keeps_text_only_messages_on_chat_completions(settings, monkeypatch):
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((request.method, path))
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llm-default", "max_model_len": 40960}]})
        if path.endswith("/chat/prompt_tokens"):
            return httpx.Response(200, json={"count": 42})
        if path.endswith("/chat/completions"):
            sse = (
                'data: {"choices":[{"delta":{"content":"纯文本"},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{"content":"流式回复"},"finish_reason":"stop"}],"usage":{"prompt_tokens":42,"completion_tokens":6}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        raise AssertionError(f"Unexpected path {path}")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**(kwargs | {"transport": httpx.MockTransport(handler)})),
    )

    provider = APIProvider(
        settings.data["omni"]
        | {
            "base_url": "https://api.test/llm/v1",
            "model": "llm-default",
            "context_source": "model_card",
            "prompt_token_endpoint": True,
        }
    )
    chunks: list[str] = []
    try:
        reply = await provider.generate_text_stream(
            [{"role": "user", "content": "今天天气怎么样？"}],
            max_tokens=128,
            on_content=chunks.append,
        )
        assert reply == "纯文本流式回复"
        assert chunks == ["纯文本", "流式回复"]
    finally:
        await provider.close()

    paths = [path.rsplit("/llm/v1/", 1)[-1] for _, path in requests]
    assert paths == ["models", "chat/prompt_tokens", "chat/completions"]


async def test_api_provider_multimodal_window_exceeded_rejects_before_responses(settings, monkeypatch):
    called_responses = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_responses
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llm-default", "max_model_len": 4096}]})
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 4050})
        if request.url.path.endswith("/responses"):
            called_responses = True
        raise AssertionError(f"Unexpected path {request.url.path}")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**(kwargs | {"transport": httpx.MockTransport(handler)})),
    )

    provider = APIProvider(
        settings.data["omni"]
        | {
            "base_url": "https://api.test/llm/v1",
            "model": "llm-default",
            "context_source": "model_card",
        }
    )
    try:
        with pytest.raises(ContextWindowExceeded):
            await provider.generate_text(_multimodal_messages(), max_tokens=128)
        assert called_responses is False
    finally:
        await provider.close()


async def test_generate_image_text_retries_busy_and_meters_thinking(runtime):
    attempts: list[dict] = []
    turns = OperationTurns(runtime.operation_generation_lock, lambda: False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 100})
        attempts.append(body)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"code": "gateway_busy"}})
        return httpx.Response(
            200,
            json={
                "id": "resp_retry_1",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "重试成功"}],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 8},
            },
        )

    row, _ = runtime.browsing_repository.create_round(
        "mm-meter", runtime.character, BrowsingPolicy().model_dump(), 0, True
    )
    async with httpx.AsyncClient(
        base_url="http://model/llm/v1/", transport=httpx.MockTransport(handler)
    ) as client:
        counted = await count_image_prompt_tokens(client, "llm-default", _multimodal_messages())
        assert counted == 100

        ticket = await turns.acquire("background")
        token = operation_ticket.set((turns, ticket))
        try:
            with GenerationMeter(runtime.browsing_repository, row["id"]):
                text, usage = await generate_image_text(
                    client,
                    "llm-default",
                    _multimodal_messages(),
                    512,
                    enable_thinking=True,
                    thinking_tokens=128,
                    temperature=0.2,
                )
        finally:
            operation_ticket.reset(token)
            turns.release(ticket)

    assert text == "重试成功"
    assert usage == {"prompt_tokens": 100, "completion_tokens": 8}
    assert len(attempts) == 2
    assert attempts[0]["chat_template_kwargs"] == {"enable_thinking": True}
    assert attempts[0]["thinking_token_budget"] == 128
    assert attempts[0]["temperature"] == 0.2
    assert runtime.browsing_repository.round(row["id"])["budget"]["model_calls"] == 1


async def test_generate_image_text_streams_incrementally_and_settles_meter(runtime):
    seen_deltas: list[str] = []
    seen_payloads: list[dict] = []
    turns = OperationTurns(runtime.operation_generation_lock, lambda: False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 90})
        seen_payloads.append(body)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            content=_sse_bytes(
                [
                    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "甲"}),
                    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "乙"}),
                    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "丙"}),
                    (
                        "response.completed",
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_stream_1",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "status": "completed",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "甲乙丙"}],
                                    }
                                ],
                                "usage": {"input_tokens": 90, "output_tokens": 6},
                            },
                        },
                    ),
                ]
            ),
        )

    row, _ = runtime.browsing_repository.create_round(
        "mm-stream-meter", runtime.character, BrowsingPolicy().model_dump(), 0, True
    )
    async with httpx.AsyncClient(
        base_url="http://model/llm/v1/", transport=httpx.MockTransport(handler)
    ) as client:
        ticket = await turns.acquire("background")
        token = operation_ticket.set((turns, ticket))
        try:
            with GenerationMeter(runtime.browsing_repository, row["id"]):
                text, usage = await generate_image_text(
                    client,
                    "llm-default",
                    _multimodal_messages(),
                    256,
                    on_content=seen_deltas.append,
                )
        finally:
            operation_ticket.reset(token)
            turns.release(ticket)

    assert seen_deltas == ["甲", "乙", "丙"]
    assert text == "甲乙丙"
    assert usage == {"prompt_tokens": 90, "completion_tokens": 6}
    assert seen_payloads[0]["stream"] is True
    budget = runtime.browsing_repository.round(row["id"])["budget"]
    assert budget["model_calls"] == 1
    assert budget["input_tokens"] == 90
    assert budget["output_tokens"] == 6


@pytest.mark.parametrize(
    ("status_code", "headers", "body_bytes", "exc_type", "match"),
    [
        (
            200,
            {"content-type": "application/json"},
            json.dumps({"id": "resp_json_only", "status": "completed", "output": []}).encode("utf-8"),
            ValueError,
            "text/event-stream",
        ),
        (
            200,
            {"content-type": "text/event-stream"},
            _sse_bytes([("response.output_text.delta", {"type": "response.output_text.delta", "delta": "半句"})]),
            ValueError,
            "意外中断",
        ),
        (
            200,
            {"content-type": "text/event-stream"},
            _sse_bytes([
                ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "半句"}),
                ("response.completed", {"type": "response.completed", "response": {
                    "id": "resp_stream", "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "半句话"}]}],
                    "usage": {"input_tokens": 20, "output_tokens": 3},
                }}),
            ]),
            ValueError,
            "正文不一致",
        ),
        (
            200,
            {"content-type": "text/event-stream"},
            _sse_bytes(
                [
                    (
                        "response.output_item.added",
                        {"type": "response.output_item.added", "item": {"type": "function_call", "name": "evil"}},
                    )
                ]
            ),
            ValueError,
            "工具调用",
        ),
        (
            200,
            {"content-type": "text/event-stream"},
            _sse_bytes(
                [
                    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "截断"}),
                    (
                        "response.incomplete",
                        {
                            "type": "response.incomplete",
                            "response": {
                                "id": "resp_inc",
                                "status": "incomplete",
                                "incomplete_details": {"reason": "max_output_tokens"},
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "截断"}],
                                    }
                                ],
                                "usage": {"input_tokens": 20, "output_tokens": 16},
                            },
                        },
                    ),
                ]
            ),
            IncompleteResponseOutput,
            "16 token",
        ),
    ],
)
async def test_generate_image_text_stream_error_and_incomplete_paths(
    status_code, headers, body_bytes, exc_type, match
):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers=headers, content=body_bytes)

    emitted: list[str] = []
    async with httpx.AsyncClient(
        base_url="http://model/llm/v1/", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(exc_type, match=match):
            await generate_image_text(
                client,
                "llm-default",
                _multimodal_messages(),
                16,
                on_content=emitted.append,
            )


async def test_generate_image_text_stream_propagates_cancellation(runtime):
    class CancellingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
            raise asyncio.CancelledError()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 50})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=CancellingStream())

    row, _ = runtime.browsing_repository.create_round(
        "mm-stream-cancel", runtime.character, BrowsingPolicy().model_dump(), 0, True
    )
    emitted: list[str] = []
    async with httpx.AsyncClient(
        base_url="http://model/llm/v1/", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(asyncio.CancelledError):
            with GenerationMeter(runtime.browsing_repository, row["id"]):
                await generate_image_text(
                    client,
                    "llm-default",
                    _multimodal_messages(),
                    128,
                    on_content=emitted.append,
                )

    assert emitted == ["hi"]
    # Reservation remains unsettled on cancellation (output_tokens stays at reserved 128).
    budget = runtime.browsing_repository.round(row["id"])["budget"]
    assert budget["model_calls"] == 1
    assert budget["output_tokens"] == 128


@pytest.mark.parametrize("has_usage", [True, False])
async def test_live_scene_uses_one_metered_image_generation_without_native_retry(settings, monkeypatch, has_usage):
    settings.data["omni"].update(base_url="https://api.test/v1", model="voice", responses_model="vision")
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "vision", "max_model_len": 8192}]})
        body = json.loads(request.content)
        assert body["model"] == "vision" and body["input"][-1]["content"][0]["type"] == "input_image"
        assert body["text"]["format"]["schema"]["properties"]["reply_to"]["items"]["enum"] == ["event"]
        if request.url.path.endswith("/prompt_tokens"):
            return httpx.Response(200, json={"count": 285})
        return httpx.Response(200, json={
            "id": "scene", "status": "completed",
            "output": [{"type": "message", "content": [{
                "type": "output_text", "text": '{"spoken_text":"看见了。","reply_to":["event"]}'
            }]}],
            "usage": {"input_tokens": 285, "output_tokens": 20} if has_usage else {},
        })

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(handler)))
    llm = create_llm(settings)
    vision = ApiVideoEvidenceProvider(SimpleNamespace(llm=llm), {"model": "vision", "base_url": "https://api.test/v1"}, background=True)
    png = base64.b64decode(TINY_PNG_URI.partition(",")[2])
    scene = LiveScene("session", time.monotonic(), "桌面", png, "image/png", 1, 1)
    args = (scene, [{"role": "user", "content": "看得到吗？"}], {"max_tokens": 128}, "event")
    try:
        if has_usage:
            assert (await vision.generate_live_reply(*args)).spoken_text == "看见了。"
            assert llm.last_usage == {"prompt_tokens": 285, "completion_tokens": 20}
        else:
            with pytest.raises(ValueError, match="图文用量"):
                await vision.generate_live_reply(*args)
    finally:
        await vision.close()
        await llm.close()
    assert paths == ["/llm/v1/models", "/llm/v1/responses/prompt_tokens", "/llm/v1/responses"]
