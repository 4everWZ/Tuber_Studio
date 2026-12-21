"""Background language-model turns. The caller owns tools, history and side effects."""

import asyncio
import hashlib
import json
import logging
import time
from copy import deepcopy
from dataclasses import dataclass
from weakref import WeakKeyDictionary

import httpx

from ...core.errors import ContextWindowExceeded
from ...core.meter import current_meter, release_generation, reserve_generation, settle_generation
from ...core.models import ResponsesConfig
from ...core.sse import event_data
from ...core.turns import (
    check_model_request,
    defer_background_request,
    mark_model_request,
    prepare_model_request,
)
from .http_api import (
    InferenceBudgetExceeded,
    InferenceQueueBusy,
    api_client,
    check_response_status,
    inference_model_card,
    response_json,
)
from .providers import parse_json_object
from .reasoning import card_efforts
from .reasoning_wire import reasoning_options


@dataclass(frozen=True)
class FunctionCall:
    call_id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class ResponseTurn:
    id: str
    calls: tuple[FunctionCall, ...]
    text: str
    raw: dict


class EmptyResponseTurn(ValueError):
    """A completed generation with no action or visible answer to consume."""

    def __init__(self, response_id):
        super().__init__("Responses 没有工具请求或可交付正文")
        self.response_id = response_id


class IncompleteResponseOutput(InferenceBudgetExceeded):
    """An output limit with private diagnostics and no executable result."""

    def __init__(self, output_budget, visible_output, usage):
        super().__init__(f"后台 Responses 已用完本轮思考和输出的 {output_budget} token 额度。")
        self.visible_output = visible_output
        self.usage = usage
        self.reason = "max_output_tokens"


def _turn(data, allowed, output_budget):
    identity, output = data.get("id"), data.get("output")
    if not isinstance(identity, str) or not identity.strip() or not isinstance(output, list):
        raise ValueError("Responses 未返回有效的 ID 和输出列表")
    incomplete = data.get("incomplete_details")
    if (data.get("status") == "incomplete" and isinstance(incomplete, dict)
            and incomplete.get("reason") == "max_output_tokens"):
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
        reported_usage = {
            key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens")
            if type(usage.get(key)) is int and usage[key] >= 0
        }
        reasoning_tokens = details.get("reasoning_tokens")
        if type(reasoning_tokens) is int and reasoning_tokens >= 0:
            reported_usage["output_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
        visible_output = "".join(
            part["text"]
            for item in output if isinstance(item, dict) and item.get("type") == "message"
            and item.get("role") in (None, "assistant") and isinstance(item.get("content"), list)
            for part in item["content"] if isinstance(part, dict) and part.get("type") == "output_text"
            and isinstance(part.get("text"), str)
        )
        logging.getLogger(__name__).warning(
            "后台 Responses 触发输出预算上限: max_output_tokens=%s output_tokens=%s reasoning_tokens=%s",
            output_budget,
            reported_usage.get("output_tokens"),
            reported_usage.get("output_tokens_details", {}).get("reasoning_tokens"),
        )
        raise IncompleteResponseOutput(output_budget, visible_output or None, reported_usage)
    if data.get("status") != "completed" or data.get("error"):
        raise ValueError("Responses 未完整结束；不得执行工具或交付结果")
    calls, text, seen = [], [], set()
    for item in output:
        if not isinstance(item, dict) or item.get("status") not in (None, "completed"):
            raise ValueError("Responses 输出未完整结束")
        if item.get("type") == "reasoning":
            continue
        if item.get("type") == "message" and isinstance(item.get("content"), list):
            for part in item["content"]:
                if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                    raise ValueError("Responses 未返回可交付的正文")
                text.append(part["text"])
        elif item.get("type") == "function_call":
            call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
            if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
                raise ValueError("Responses 工具调用 ID 缺失或重复")
            if not isinstance(name, str) or name not in allowed or not isinstance(arguments, str):
                raise ValueError("Responses 工具未声明或参数无效")
            parsed = json.loads(arguments)
            if not isinstance(parsed, dict):
                raise ValueError("Responses 工具参数须为 JSON 对象")
            calls.append(FunctionCall(call_id, name, parsed))
            seen.add(call_id)
        else:
            raise ValueError("Responses 返回了不支持的输出类型")
    if not calls and not any(part.strip() for part in text):
        raise EmptyResponseTurn(identity)
    return ResponseTurn(identity, tuple(calls), "".join(text).strip(), data)


def thinking_budget(max_tokens):
    """Leave at least half of the output allowance for the tool call or visible text."""
    if max_tokens < 1024:
        return max_tokens // 4
    return min(2048, max_tokens // 2)


def _convert_multimodal_messages(messages):
    """Convert OpenAI-style multimodal messages into Responses API input items."""
    items = []
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            converted = []
            for item in content:
                kind = item.get("type") if isinstance(item, dict) else None
                if kind == "text":
                    converted.append({"type": "input_text", "text": item["text"]})
                elif (
                    kind == "image_url"
                    and isinstance(item.get("image_url"), dict)
                    and isinstance(item["image_url"].get("url"), str)
                    and item["image_url"]["url"].startswith("data:image/")
                ):
                    converted.append(
                        {"type": "input_image", "image_url": item["image_url"]["url"], "detail": "auto"}
                    )
                else:
                    raise ValueError("后台视觉只接受内嵌图片和文本")
            content = converted
        items.append({"role": message["role"], "content": content})
    return items


def _image_payload(model, messages, enable_thinking, reasoning_efforts, schema=None):
    payload = {"model": model, "input": _convert_multimodal_messages(messages), "store": False}
    if schema is not None:
        payload["text"] = {"format": {
            "type": "json_schema", "name": "frame_observation", "schema": deepcopy(schema), "strict": True,
        }}
    return payload | reasoning_options(enable_thinking, reasoning_efforts, responses=True)


async def count_image_prompt_tokens(client, model, messages, *, enable_thinking=None, reasoning_efforts=(), schema=None):
    """Count prompt tokens for image-bearing messages via POST responses/prompt_tokens."""
    payload = _image_payload(model, messages, enable_thinking, reasoning_efforts, schema)
    measured = await response_json(client, "POST", "responses/prompt_tokens", payload=payload, timeout=10)
    count = measured.get("count")
    if type(count) is not int or count < 1:
        raise ValueError("后台 Responses 未返回有效的图文输入计量")
    return count


async def read_responses_text_stream(response, on_content, max_tokens):
    """Consume an SSE `/llm/v1/responses` stream, emit incremental text deltas, and validate completion."""
    await check_response_status(response)
    if "text/event-stream" not in response.headers.get("content-type", "").lower():
        raise ValueError("模型流式 Responses 未返回 text/event-stream")
    chunks: list[str] = []
    terminal_response: dict | None = None
    async for fragment in event_data(response.aiter_lines()):
        if fragment == "[DONE]":
            break
        packet = parse_json_object(fragment)
        event_type = packet.get("type")
        if event_type == "error" or packet.get("error"):
            raise ValueError("模型流返回错误")
        if event_type == "response.output_text.delta":
            delta = packet.get("delta")
            if isinstance(delta, str) and delta:
                chunks.append(delta)
                on_content(delta)
        elif event_type in {"response.function_call_arguments.delta", "response.function_call_arguments.done"} or (
            event_type == "response.output_item.added"
            and isinstance(packet.get("item"), dict)
            and packet["item"].get("type") == "function_call"
        ):
            raise ValueError("模型流返回未授权的工具调用")
        elif event_type in {"response.completed", "response.incomplete"}:
            resp_obj = packet.get("response")
            if isinstance(resp_obj, dict):
                terminal_response = resp_obj
        elif event_type == "response.failed":
            raise ValueError("Responses 流式生成失败；未完整结束")
    if not isinstance(terminal_response, dict):
        raise ValueError("模型流意外中断")
    turn = _turn(terminal_response, set(), max_tokens)
    usage = terminal_response.get("usage") or {}
    tokens = {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens")}
    if any(type(count) is not int or count < 0 for count in tokens.values()):
        raise ValueError("后台 Responses 未返回有效图文用量")
    text = "".join(chunks)
    if text and text.strip() != turn.text:
        raise ValueError("Responses 流式增量与最终正文不一致")
    if not text and turn.text:
        text = turn.text
        on_content(text)
    return text, tokens


async def generate_image_text(
    client,
    model,
    messages,
    max_tokens,
    *,
    enable_thinking=True,
    thinking_tokens=None,
    reasoning_efforts=(),
    temperature=None,
    on_content=None,
    timeout=None,
    schema=None,
    context_window=None,
    use_remaining_window=False,
):
    """Generate visible natural text for multimodal messages via POST responses (SSE when on_content is set)."""
    payload = _image_payload(model, messages, enable_thinking, reasoning_efforts, schema)
    payload["max_output_tokens"] = max_tokens
    if enable_thinking:
        payload["thinking_token_budget"] = (
            thinking_tokens
            if type(thinking_tokens) is int and thinking_tokens >= 0
            else thinking_budget(max_tokens)
        )
    if temperature is not None:
        payload["temperature"] = temperature
    await prepare_model_request()
    reservation = None
    if context_window is not None or current_meter.get() is not None:
        measured = await response_json(client, "POST", "responses/prompt_tokens", payload=payload, timeout=timeout)
        count = measured.get("count")
        if type(count) is not int or count < 1:
            raise ValueError("后台 Responses 未返回有效的图文输入计量")
        if context_window is not None and count + max_tokens > context_window:
            if not use_remaining_window or count >= context_window:
                raise ContextWindowExceeded("图文输入超出API窗口预算")
            max_tokens = payload["max_output_tokens"] = context_window - count
            if enable_thinking:
                payload["thinking_token_budget"] = min(payload["thinking_token_budget"], thinking_budget(max_tokens))
        reservation = reserve_generation(count, max_tokens)

    def settle(tokens):
        if context_window is not None and tokens["prompt_tokens"] + max_tokens > context_window:
            raise ContextWindowExceeded("图文实际计量超窗；未采用结果")
        settle_generation(reservation, tokens)

    mark_model_request()
    if on_content is None:
        try:
            data = await response_json(client, "POST", "responses", payload=payload, timeout=timeout)
        except InferenceQueueBusy as error:
            if not await defer_background_request(error.retry_after):
                release_generation(reservation)
                raise
            mark_model_request()
            try:
                data = await response_json(client, "POST", "responses", payload=payload, timeout=timeout)
            except InferenceQueueBusy:
                release_generation(reservation)
                raise
        usage = data.get("usage") or {}
        tokens = {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens")}
        if any(type(count) is not int or count < 0 for count in tokens.values()):
            raise ValueError("后台 Responses 未返回有效图文用量")
        settle(tokens)
        return _turn(data, set(), max_tokens).text, tokens

    stream_payload = payload | {"stream": True}
    stream_options: dict = {"json": stream_payload}
    if timeout is not None:
        stream_options["timeout"] = timeout

    async def _stream_once():
        async with client.stream("POST", "responses", **stream_options) as response:
            return await read_responses_text_stream(response, on_content, max_tokens)

    try:
        text, tokens = await _stream_once()
    except InferenceQueueBusy as error:
        if not await defer_background_request(error.retry_after):
            release_generation(reservation)
            raise
        mark_model_request()
        try:
            text, tokens = await _stream_once()
        except InferenceQueueBusy:
            release_generation(reservation)
            raise
    settle(tokens)
    return text, tokens


async def generate_image_json(client, model, messages, schema, max_tokens, *, thinking_tokens,
                              enable_thinking=True, reasoning_efforts=(), on_content=None,
                              temperature=None, context_window=None, use_remaining_window=False):
    """Use the same image transport and metering as visible text, with the JSON format attached."""
    text, tokens = await generate_image_text(
        client, model, messages, max_tokens, schema=schema, enable_thinking=enable_thinking,
        thinking_tokens=thinking_tokens, reasoning_efforts=reasoning_efforts, on_content=on_content,
        temperature=temperature, context_window=context_window, use_remaining_window=use_remaining_window,
    )
    return parse_json_object(text), tokens


class _ModelCard:
    """Short-lived capability snapshot shared by a settings object's per-turn clients."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.expires = 0
        self.window = None
        self.efforts = ()

    async def refresh(self, client, model):
        async with self.lock:
            if time.monotonic() < self.expires:
                return
            try:
                card = await inference_model_card(client, model, for_generation=True)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {404, 405, 501}:
                    raise
                card = {}
            self.window = card.get("max_model_len")
            self.efforts = card_efforts(card)
            self.expires = time.monotonic() + 30


_settings_cards = WeakKeyDictionary()


class ResponsesClient:
    def __init__(self, config, api_key=None, *, model_card=False):
        self.config = ResponsesConfig.model_validate(config)
        self.client = api_client(self.config.model_dump(), api_key)
        self._discover_card = model_card
        self._card = _ModelCard()
        self._last_token_count = None

    @classmethod
    def from_settings(cls, settings):
        discover = settings.data["omni"].get("context_source") == "model_card"
        key = settings.provider_key("omni")
        instance = cls(settings.responses_config, key, model_card=discover)
        if discover:
            binding = (instance.config.base_url, instance.config.model, hash(key))
            previous = _settings_cards.get(settings)
            if previous and previous[0] == binding:
                instance._card = previous[1]
            else:
                _settings_cards[settings] = binding, instance._card
        return instance

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        await self.client.aclose()

    async def request(self, **options):
        """Return the validated wire response to a caller managing its own history."""
        return (await self.create(**options)).raw

    async def reasoning_levels(self) -> tuple[str, ...]:
        await self._card.refresh(self.client, self.config.model)
        self._discover_card = True
        return self._card.efforts

    async def context_window(self):
        await self.reasoning_levels()
        size = self._card.window
        if type(size) is not int or size < 4096:
            raise ValueError("后台 Responses 服务未实报可用上下文窗口")
        return size

    async def _request_payload(
        self, input, *, tools=(), previous_response_id=None, instructions=None, max_output_tokens=None,
        tool_choice=None, parallel_tool_calls: bool | None = None, store=True, thinking=True,
        thinking_budget_tokens=None, temperature: float | None = None,
    ):
        budget = self.config.max_output_tokens if max_output_tokens is None else max_output_tokens
        if type(budget) is not int or budget <= 0:
            raise ValueError("Responses 输出额度须为正整数")
        # Freeze caller-owned history and tool schemas before the first await.
        # The metered request must also be the one sent after admission or a queue retry.
        input, definitions, tool_choice = deepcopy((input, list(tools), tool_choice))
        names = set()
        for tool in definitions:
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("name"), str):
                raise ValueError("Responses 仅支持具名 function 工具")
            if not tool["name"].strip() or tool["name"] in names:
                raise ValueError("Responses 工具名不能为空或重复")
            names.add(tool["name"])
        if thinking and self._discover_card:
            await self.reasoning_levels()
        payload = {"model": self.config.model, "input": input, "tools": definitions,
                   "max_output_tokens": budget, "store": store}
        payload.update(reasoning_options(thinking, self._card.efforts, responses=True))
        if thinking:
            default_thinking = thinking_budget(budget)
            payload["thinking_token_budget"] = (
                min(thinking_budget_tokens, default_thinking)
                if type(thinking_budget_tokens) is int and thinking_budget_tokens > 0
                else default_thinking
            )
        if previous_response_id is not None:
            payload["previous_response_id"] = previous_response_id
        if instructions is not None:
            payload["instructions"] = instructions
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if parallel_tool_calls is not None:
            payload["parallel_tool_calls"] = parallel_tool_calls
        if temperature is not None:
            payload["temperature"] = temperature
        return payload, names

    async def count_input_tokens(self, input, **options):
        payload, _ = await self._request_payload(input, **options)
        return await self._measure(payload)

    async def _measure(self, payload):
        # JSON schema field order can affect rendered tool tokens. Do not retain
        # conversation text or inline images in the count cache.
        key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()).digest()
        if self._last_token_count is not None and self._last_token_count[0] == key:
            return self._last_token_count[1]
        measured = await response_json(self.client, "POST", "responses/prompt_tokens", payload=payload)
        count = measured.get("count")
        if type(count) is not int or count < 1:
            raise ValueError("后台 Responses 未实报有效输入计量")
        self._last_token_count = key, count
        return count

    async def create(self, input, *, defer_queue_busy=True, **options):
        payload, names = await self._request_payload(input, **options)
        budget = payload["max_output_tokens"]
        await prepare_model_request()
        reservation = None
        if current_meter.get() is not None:
            measured = await self._measure(payload)
            check_model_request()
            reservation = reserve_generation(measured, budget)
        mark_model_request()
        try:
            data = await response_json(self.client, "POST", "responses", payload=payload)
        except InferenceQueueBusy as error:
            if not defer_queue_busy or not await defer_background_request(error.retry_after):
                release_generation(reservation)
                raise
            check_model_request()
            mark_model_request()
            try:
                data = await response_json(self.client, "POST", "responses", payload=payload)
            except InferenceQueueBusy:
                release_generation(reservation)
                raise
        usage = data.get("usage") or {}
        settle_generation(reservation, {
            "prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens"),
        })
        return _turn(data, names, budget)

    async def submit_results(self, turn, outputs, **options):
        if not turn.calls or {call.call_id for call in turn.calls} != outputs.keys():
            raise ValueError("工具结果必须与该轮的全部 call_id 一一对应")
        items = []
        for call in turn.calls:
            result = outputs[call.call_id]
            items.append({"type": "function_call_output", "call_id": call.call_id,
                          "output": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, allow_nan=False)})
        return await self.create(items, previous_response_id=turn.id, **options)
