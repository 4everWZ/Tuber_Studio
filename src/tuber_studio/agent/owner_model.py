"""Structured operator requests share the same gateway, budget and foreground priority."""

import asyncio

import httpx
from fastapi import HTTPException

from ..core.identity import without_model_identity
from ..core.meter import budgeted_call
from ..core.store import dump
from ..core.turns import model_request_guard


def chat_model_provider(runtime):
    """Resolve foreground text chat provider (9B /llm/v1 in runtime; test doubles preserved)."""
    fn = getattr(runtime, "foreground_chat_llm", None)
    return fn() if callable(fn) else (getattr(runtime, "chat_llm", None) or runtime.llm)


def text_generation_slot(runtime):
    """Enter strict-priority foreground chat slot, falling back cleanly for minimal test doubles."""
    fn = getattr(runtime, "chat_text_generation", None)
    return (fn or runtime.operator_generation)()


async def generate_owner_command(
    runtime, instruction, content, model, *, max_tokens=512, schema=None, background=False, verify=None
):
    messages = [{"role": "system", "content": instruction}, {"role": "user", "content": dump(content)}]
    try:
        slot = runtime.offline_generation("background") if background else text_generation_slot(runtime)
        with model_request_guard(verify):
            if verify:
                verify()
            async with slot, asyncio.timeout(90):
                if verify:
                    verify()
                with without_model_identity():
                    provider = runtime.operation_llm if background else chat_model_provider(runtime)
                    generate = getattr(provider, "generate_operator_json", provider.generate_json)
                    value = await budgeted_call(
                        provider,
                        lambda: generate(messages, schema or model.model_json_schema(), max_tokens=max_tokens),
                        messages,
                        max_tokens=max_tokens,
                    )
        return model.model_validate(value)
    except (ValueError, TimeoutError, httpx.HTTPError) as error:
        raise HTTPException(503, "模型暂时无法理解这条消息，可重试或使用快捷操作。") from error


def routing_client(runtime):
    """Return the background Responses client when dual-brain routing is available."""
    provider = chat_model_provider(runtime)
    if not getattr(provider, "uses_model_card", False):
        return None
    tasks = getattr(runtime, "tasks", None)
    get_client = getattr(tasks, "responses_client", None)
    if not callable(get_client):
        return None
    client = get_client()
    if client is None:
        return None
    if getattr(client, "_requires_omni_key", False):
        settings = getattr(runtime, "settings", None)
        if not settings or not settings.provider_key("omni"):
            return None
    return client
