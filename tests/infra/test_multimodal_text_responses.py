"""Tests for L1 multimodal text routing via Responses API."""

from __future__ import annotations

import json

import httpx
import pytest

from tuber_studio.core.errors import ContextWindowExceeded
from tuber_studio.core.meter import GenerationMeter
from tuber_studio.core.turns import operation_ticket
from tuber_studio.infra.inference.api_providers import APIProvider, _has_image_parts
from tuber_studio.infra.inference.responses_provider import (
    count_image_prompt_tokens,
    generate_image_text,
)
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
        assert chunks == ["看到一条蓝色小鲸鱼啦！"]
        assert provider.last_finish_reason == "stop"
        assert provider.last_content == "看到一条蓝色小鲸鱼啦！"
        assert provider.last_content_characters == len("看到一条蓝色小鲸鱼啦！")
        assert provider.last_usage == {"prompt_tokens": 321, "completion_tokens": 12}

        streamed = await provider.generate_text_stream(
            messages,
            max_tokens=256,
            on_stage=stages.append,
            on_content=chunks.append,
        )
        assert streamed == "看到一条蓝色小鲸鱼啦！"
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
