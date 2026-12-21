"""OpenAI-compatible text and reserved image transports, independent of local workers."""

import asyncio
import hashlib
import json
import time
from collections import OrderedDict

from ...core.config import chat_profile, operation_profile
from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.identity import provider_identity_messages
from ...core.meter import release_generation, reserve_generation, settle_generation
from ...core.turns import defer_background_request, mark_model_request, prepare_model_request
from .http_api import (
    InferenceBudgetExceeded,
    InferenceQueueBusy,
    api_client,
    inference_model_card,
    models_health,
    response_json,
)
from .providers import (
    chat_stream_payload,
    generate_operation_reply,
    json_schema_text,
    parse_json_object,
    public_error,
    read_chat_stream,
    reply_schema,
    single_system_messages,
    validate_reply,
)
from .reasoning import card_efforts
from .reasoning_wire import reasoning_options
from .responses_provider import (
    count_image_prompt_tokens,
    generate_image_json,
    generate_image_text,
    thinking_budget,
)


def _has_image_parts(messages) -> bool:
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in content
        ):
            return True
    return False


def create_llm(settings):
    provider = APIProvider(settings.data["omni"], settings.provider_key("omni"))
    # The native Omni image relay omits usage. Route images directly to the
    # metered Responses endpoint before issuing any generation request.
    if provider.responses_images:
        provider.image_provider = create_chat_llm(settings)
    return provider


def create_chat_llm(settings):
    return APIProvider(chat_profile(settings.data["omni"]), settings.provider_key("omni"))


def create_operation_llm(settings):
    return APIProvider(operation_profile(settings.data["omni"]), settings.provider_key("omni"), background=True)


class APIProvider:
    generation_metered = True
    supports_operation_web_fetch = True
    capacity_verified = False
    capacity_source = "operator_declared"
    token_accounting = "api_usage_probe"
    is_sleeping = None

    def __init__(self, config, api_key=None, *, background=False):
        self.config = config
        self.background = background
        self.client = api_client(config, api_key)
        self.last_tokens = self.server_tokens = None
        self.profile_error = None
        self.uses_model_card = config.get("context_source") == "model_card"
        self.responses_images = self.uses_model_card and bool(config.get("prompt_token_endpoint"))
        self.image_provider = None
        self.reasoning_efforts = ()
        self.window_observed_at = None
        if self.uses_model_card:
            self.capacity_source = "model_card"
        self.counts = OrderedDict()
        self.count_lock = asyncio.Lock()

    async def close(self):
        try:
            await self.client.aclose()
        finally:
            if self.image_provider is not None:
                await self.image_provider.close()

    def adopt_model_card(self, card):
        self.adopt_context_window(card.get("max_model_len"))
        self.reasoning_efforts = card_efforts(card)

    async def reasoning_levels(self) -> tuple[str, ...]:
        if self.uses_model_card:
            await self.ensure_capacity()
        return self.reasoning_efforts

    def adopt_context_window(self, window):
        if not self.uses_model_card or type(window) is not int or not 4096 <= window <= 2_147_483_647:
            raise ValueError("模型卡未实报有效的上下文窗口")
        if window != self.server_tokens:
            self.counts.clear()
        self.server_tokens = window
        self.capacity_verified = True
        self.window_observed_at = time.monotonic()
        self.profile_error = None

    @property
    def capacity_window(self):
        if self.uses_model_card:
            if self.server_tokens is None:
                raise ValueError("推理端的模型窗口尚不可用")
            return self.server_tokens
        return self.config["context_tokens"] * 95 // 100

    async def ensure_capacity(self, *, refresh=False, for_generation=True):
        if self.uses_model_card:
            if refresh or self.window_observed_at is None or time.monotonic() - self.window_observed_at >= 30:
                try:
                    card = await inference_model_card(self.client, self.config["model"], for_generation=for_generation)
                    self.adopt_model_card(card)
                except Exception as error:
                    self.server_tokens = self.window_observed_at = None
                    self.reasoning_efforts = ()
                    self.capacity_verified = False
                    self.profile_error = public_error(error)
                    self.counts.clear()
                    raise
            self.profile_error = None
            return
        window = self.config["context_tokens"]
        if type(window) is not int or not 4096 <= window <= self.config["native_context_tokens"]:
            self.profile_error = "API窗口超出配置的服务上限"
            raise ValueError(self.profile_error)
        self.profile_error = None

    async def health(self):
        try:
            await self.ensure_capacity(refresh=True, for_generation=False)
            if self.uses_model_card:
                return {"available": True, "detail": "API模型可达；窗口来自服务实报",
                        "capacity_source": self.capacity_source, "server_context_tokens": self.server_tokens}
            result = await models_health(self.client, self.config["model"])
            return result | {"capacity_source": self.capacity_source, "server_context_tokens": None}
        except Exception as error:
            self.profile_error = public_error(error)
            raise

    def _thinking(self, override, *, default=None):
        value = self.config.get("enable_thinking") if override is None else override
        if value is not None and type(value) is not bool:
            raise ValueError("思考设置须为布尔值或None")
        return default if value is None else value

    def chat_payload(self, messages, *, enable_thinking=None, schema=None):
        payload = {
            "model": self.config["model"],
            "messages": single_system_messages(provider_identity_messages(self, messages)),
        }
        thinking = self._thinking(enable_thinking)
        if self.uses_model_card:
            payload.update(reasoning_options(thinking, self.reasoning_efforts))
        # The gateway can render the selected response format into the prompt.
        if schema is not None:
            contract = self.config.get("structured_output")
            if contract == "json_schema":
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "structured_reply", "schema": schema, "strict": True},
                }
            elif contract == "structural_tag":
                payload["structured_outputs"] = {"structural_tag": json.dumps({
                    "type": "structural_tag",
                    "format": {"type": "json_schema", "json_schema": schema, "max_whitespace_cnt": 1},
                }, ensure_ascii=False, separators=(",", ":"))}
            else:
                payload["response_format"] = {"type": "json_object"}
        return payload

    def _reserve_counted(self, count, output):
        # The text engine counts the exact Chat template at the same backend.
        upper = count if self.background else self.capacity_window - output
        return reserve_generation(upper, output, conservative_input=True)

    def _thinking_budget(self, output):
        return min(thinking_budget(output), self.config.get("thinking_token_limit", output))

    async def _complete(self, messages, *, budget, summary=False, probe=False, schema=None,
                        on_content=None, temperature=None, enable_thinking=None, generation_reservation=None):
        thinking = self._thinking(enable_thinking)
        payload = self.chat_payload(messages, enable_thinking=thinking, schema=schema)
        payload.update(max_tokens=budget, stream=False)
        if self.background and thinking:
            payload["thinking_token_budget"] = self._thinking_budget(budget)
        # Structured thinking can lose the final answer when the gateway
        # suppresses its separate reasoning field. Consumers read only content.
        if self.uses_model_card and not self.background:
            payload["include_reasoning"] = schema is not None and thinking is True
        if not probe:
            payload["temperature"] = temperature if temperature is not None else self.config.get(
                "summary_temperature" if summary else "temperature", 0.2 if summary else 0.7
            )
            if self.uses_model_card:
                payload.update({key: self.config[key] for key in ("top_k", "top_p") if key in self.config})
        await prepare_model_request()
        reservation = (
            reserve_generation(
                self.capacity_window - budget, budget, conservative_input=True
            )
            if probe
            else generation_reservation
        )
        mark_model_request()
        timeout = self.config.get("compaction_timeout_seconds" if summary else "prefill_timeout_seconds", 600)
        if on_content is None:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    data = await response_json(self.client, "POST", "chat/completions", payload=payload, timeout=timeout)
                    break
                except InferenceQueueBusy as busy:
                    if time.monotonic() + busy.retry_after > deadline or not await defer_background_request(busy.retry_after):
                        release_generation(reservation)
                        raise
        else:
            try:
                async with self.client.stream("POST", "chat/completions", json=chat_stream_payload(payload),
                                              timeout=timeout) as response:
                    data = await read_chat_stream(response, on_content)
            except InferenceQueueBusy:
                release_generation(reservation)
                raise
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError("API未返回唯一完整回答")
        choice = choices[0]
        if not probe:
            self.last_finish_reason = choice.get("finish_reason")
            self.last_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            observed_message = choice.get("message")
            received = observed_message.get("content") if isinstance(observed_message, dict) else None
            self.last_content_characters = len(received) if isinstance(received, str) else None
            self.last_content = received if isinstance(received, str) else None
        if choice.get("finish_reason") not in ({"stop", "length"} if probe else {"stop"}):
            if summary:
                raise IncompleteCompaction("API摘要未完整结束；原上下文保留")
            if choice.get("finish_reason") == "length":
                raise InferenceBudgetExceeded(f"API回复未完整结束（finish_reason=length），本次输出额度为 {budget} tokens。")
            raise ValueError(f"API回复未完整结束（finish_reason={choice.get('finish_reason')}）；未提交草稿")
        message = choice.get("message", {})
        if not isinstance(message, dict) or message.get("tool_calls") or message.get("function_call"):
            raise ValueError("API返回了不允许的工具调用")
        usage = data.get("usage", {})
        if not probe:
            self.last_usage = usage if isinstance(usage, dict) else {}
        count = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if type(count) is not int or count <= 0:
            raise ValueError("API未提供有效prompt_tokens；不能可靠管理上下文")
        self.last_tokens = count
        if not probe and not isinstance(message.get("content"), str):
            raise ValueError("API未返回文本内容")
        if probe:
            settle_generation(reservation, usage)
        return message.get("content"), count

    async def count_tokens(self, messages, *, enable_thinking=None, schema=None):
        thinking = self._thinking(enable_thinking)
        if self.image_provider is not None and _has_image_parts(messages):
            return await self.image_provider.count_tokens(
                provider_identity_messages(self, messages), enable_thinking=thinking, schema=schema
            )
        await self.ensure_capacity()
        has_prompt_token_endpoint = bool(self.config.get("prompt_token_endpoint"))
        # Legacy one-token completion probes stay unstructured.
        payload = self.chat_payload(
            messages, enable_thinking=thinking, schema=schema if has_prompt_token_endpoint else None
        )
        normalized = payload["messages"]
        has_images = _has_image_parts(normalized)
        if self.background and not (has_images and self.responses_images) and any(
            not isinstance(message.get("content"), str) for message in normalized
        ):
            raise ValueError("后台 Chat 仅计量文本，图像须使用后台 Responses")
        # Schema key order can affect the rendered prompt.
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
        async with self.count_lock:
            if digest in self.counts:
                self.counts.move_to_end(digest)
                return self.counts[digest]
            if has_images and self.responses_images:
                count = await count_image_prompt_tokens(
                    self.client, self.config["model"], normalized, enable_thinking=thinking,
                    reasoning_efforts=self.reasoning_efforts, schema=schema,
                )
            elif has_prompt_token_endpoint and all(isinstance(message.get("content"), str) for message in normalized):
                result = await response_json(
                    self.client, "POST", "chat/prompt_tokens", payload=payload, timeout=10,
                )
                count = result.get("count")
                if type(count) is not int or count < 1:
                    raise ValueError("推理端未返回有效的文本 token 计数")
            else:
                _, count = await self._complete(normalized, budget=1, probe=True, enable_thinking=thinking)
            self.counts[digest] = count
            if len(self.counts) > 64:
                self.counts.popitem(last=False)
            return count

    async def prefill(self, messages):
        if self.background or (self.responses_images and _has_image_parts(messages)):
            if await self.count_tokens(messages) + 1 > (self.image_provider or self).capacity_window:
                raise ContextWindowExceeded("重建原文超出API窗口预算")
            return True
        await self.ensure_capacity()
        _, count = await self._complete(messages, budget=1, probe=True)
        if count + 1 > self.capacity_window:
            raise ContextWindowExceeded("重建原文超出API窗口预算")
        return True

    async def summarize(self, messages, *, max_tokens=None):
        budget = self.config.get("compaction_max_tokens", 2048) if max_tokens is None else max_tokens
        if self.responses_images and _has_image_parts(messages):
            return await self.generate_text(
                messages, max_tokens=budget, temperature=self.config.get("summary_temperature", 0.2)
            )
        count = await self.count_tokens(messages)
        if count + budget > self.capacity_window:
            raise ContextWindowExceeded("API压缩输入超窗")
        reservation = self._reserve_counted(count, budget)
        content, _ = await self._complete(messages, budget=budget, summary=True, generation_reservation=reservation)
        if not content.strip():
            raise IncompleteCompaction("API摘要为空；原上下文保留")
        settle_generation(reservation, self.last_usage)
        return content

    async def count_reply_tokens(self, messages, event_id, *, operation):
        schema = reply_schema(event_id, operation=operation)
        if operation or (self.responses_images and _has_image_parts(messages)):
            output = self.config.get("operations_max_tokens", 8192) if operation else self.config.get("max_tokens", 1024)
            return await self.count_json_tokens(messages, schema, max_tokens=output)
        return await self.count_tokens(messages, schema=schema)

    async def generate(self, messages, character, event_id, source_text=None, *, enable_thinking: bool | None = None):
        budget = self.config.get("max_tokens", 1024)
        enable_thinking = self._thinking(enable_thinking)
        schema = reply_schema(event_id, operation=False)
        if self.responses_images and _has_image_parts(messages):
            value = await self.generate_json(messages, schema, max_tokens=budget, enable_thinking=enable_thinking)
            return validate_reply(json.dumps(value, ensure_ascii=False), character, event_id, source_text)
        count = await self.count_tokens(messages, enable_thinking=enable_thinking, schema=schema)
        if count + budget > self.capacity_window:
            raise ContextWindowExceeded("输入超出API窗口预算；禁止静默丢弃历史")
        reservation = self._reserve_counted(count, budget)
        content, _ = await self._complete(
            messages, budget=budget, schema=schema, enable_thinking=enable_thinking, generation_reservation=reservation
        )
        reply = validate_reply(content, character, event_id, source_text)
        settle_generation(reservation, self.last_usage)
        return reply

    async def generate_text(self, messages, *, max_tokens, on_content=None, on_stage=None,
                            use_remaining_window=False, temperature=None, enable_thinking: bool | None = None):
        """Generate visible natural text with the same real API usage budget."""
        self.last_content = None
        self.last_finish_reason = None
        self.last_usage = {}
        self.last_content_characters = None
        if type(max_tokens) is not int or max_tokens < 1:
            raise ValueError("文本输出预算须为正整数")
        normalized = single_system_messages(provider_identity_messages(self, messages))
        image_prompt = self.responses_images and _has_image_parts(normalized)
        thinking = self._thinking(enable_thinking, default=True if image_prompt else None)
        target = self.image_provider if image_prompt and self.image_provider is not None else self
        count = await target.count_tokens(normalized if image_prompt else messages, enable_thinking=thinking)
        if use_remaining_window:
            max_tokens = min(max_tokens, target.capacity_window - count)
        if max_tokens < 1 or count + max_tokens > target.capacity_window:
            raise ContextWindowExceeded("文本输入超出API窗口预算；禁止静默丢弃数据")
        if on_stage:
            on_stage("generating")
        if image_prompt:
            resolved_temp = temperature if temperature is not None else self.config.get("temperature")
            timeout = self.config.get("prefill_timeout_seconds", 600)
            content, usage = await generate_image_text(
                target.client,
                target.config["model"],
                normalized,
                max_tokens,
                enable_thinking=thinking,
                reasoning_efforts=target.reasoning_efforts,
                thinking_tokens=self._thinking_budget(max_tokens) if thinking else None,
                temperature=resolved_temp,
                on_content=on_content,
                timeout=timeout,
            )
            if not content.strip():
                raise ValueError("API未返回可见文本")
            actual_prompt = usage.get("prompt_tokens")
            if type(actual_prompt) is int and actual_prompt + max_tokens > target.capacity_window:
                raise ContextWindowExceeded("API文本实际计量超窗；未采用结果")
            self.last_finish_reason = "stop"
            self.last_content = content
            self.last_content_characters = len(content)
            self.last_usage = usage
            if type(actual_prompt) is int and actual_prompt > 0:
                self.last_tokens = actual_prompt
            return content
        reservation = self._reserve_counted(count, max_tokens)
        content, actual = await self._complete(
            messages, budget=max_tokens, on_content=on_content, temperature=temperature,
            enable_thinking=thinking, generation_reservation=reservation,
        )
        if actual + max_tokens > self.capacity_window:
            raise ContextWindowExceeded("API文本实际计量超窗；未采用结果")
        settle_generation(reservation, self.last_usage)
        if not content.strip():
            raise ValueError("API未返回可见文本")
        return content

    async def generate_text_stream(self, messages, *, max_tokens, on_content=None, on_stage=None,
                                   temperature=None, enable_thinking: bool | None = None):
        """Stream visible natural text honoring the provider window budget."""
        return await self.generate_text(
            messages, max_tokens=max_tokens, on_content=on_content, on_stage=on_stage,
            use_remaining_window=self.uses_model_card, temperature=temperature,
            enable_thinking=enable_thinking,
        )

    async def generate_operation(self, messages, character, event_id, source_text=None, *, web_fetch=None):
        return await generate_operation_reply(self, messages, event_id, web_fetch=web_fetch)

    def prepare_json_messages(self, messages, schema, *, max_tokens):
        schema_text = json_schema_text(schema, max_tokens)
        # The prompt also describes the contract for providers that only support
        # JSON-object mode. Domain and source validation stay with the caller.
        messages = [
            *messages,
            {
                "role": "system",
                "content": "仅返回一个符合以下JSON Schema的JSON对象，省略代码围栏：" + schema_text,
            },
        ]
        messages = single_system_messages(provider_identity_messages(self, messages))
        if self.background and all(
            part.get("type") == "text"
            for message in messages if isinstance(message["content"], list) for part in message["content"]
        ):
            messages = [
                message | {"content": "\n".join(part["text"] for part in message["content"])}
                if isinstance(message["content"], list) else message
                for message in messages
            ]
        return messages

    async def count_json_tokens(self, messages, schema, *, max_tokens):
        """Size a JSON request before selecting history or a source chunk."""
        messages = self.prepare_json_messages(messages, schema, max_tokens=max_tokens)
        return await self.count_tokens(messages, schema=schema)

    async def generate_json(self, messages, schema, *, max_tokens, on_content=None, use_remaining_window=False,
                            temperature=None, enable_thinking: bool | None = None):
        self.last_content = None
        self.last_finish_reason = None
        self.last_usage = {}
        self.last_content_characters = None
        messages = self.prepare_json_messages(messages, schema, max_tokens=max_tokens)
        if (self.responses_images and _has_image_parts(messages)) or (
            self.background and any(isinstance(message["content"], list) for message in messages)
        ):
            thinking = self._thinking(enable_thinking, default=True)
            target = self.image_provider or self
            if not self.background:
                await target.ensure_capacity()
                if temperature is None:
                    temperature = self.config.get("temperature", 0.7)
            value, self.last_usage = await generate_image_json(
                target.client, target.config["model"], messages, schema, max_tokens,
                enable_thinking=thinking, thinking_tokens=self._thinking_budget(max_tokens) if thinking else None,
                reasoning_efforts=await target.reasoning_levels() if thinking else (),
                on_content=on_content, temperature=temperature,
                context_window=None if self.background else target.capacity_window,
                use_remaining_window=use_remaining_window,
            )
            self.last_finish_reason = "stop"
            self.last_tokens = self.last_usage["prompt_tokens"]
            self.last_content = json.dumps(value, ensure_ascii=False)
            self.last_content_characters = len(self.last_content)
            return value
        enable_thinking = self._thinking(enable_thinking)
        count = await self.count_tokens(messages, enable_thinking=enable_thinking, schema=schema)
        requested_output = max_tokens
        if use_remaining_window:
            max_tokens = min(max_tokens, self.capacity_window - count)
        if max_tokens < 1 or count + max_tokens > self.capacity_window:
            raise ContextWindowExceeded(f"结构化输入 {count} tokens，请求输出 {requested_output} tokens，"
                                        f"有效窗口 {self.capacity_window} tokens。")
        reservation = self._reserve_counted(count, max_tokens)
        content, actual = await self._complete(messages, budget=max_tokens, schema=schema,
                                               on_content=on_content, temperature=temperature,
                                               enable_thinking=enable_thinking, generation_reservation=reservation)
        if actual + max_tokens > self.capacity_window:
            raise ContextWindowExceeded(f"结构化实际输入 {actual} tokens，分配输出 {max_tokens} tokens，"
                                        f"有效窗口 {self.capacity_window} tokens。")
        value = parse_json_object(content)
        settle_generation(reservation, self.last_usage)
        return value

    async def generate_assistant_json(self, messages, schema, *, max_tokens, on_content=None, on_stage=None,
                                      temperature=None):
        if on_stage:
            on_stage("generating")
        return await self.generate_json(
            messages, schema, max_tokens=max_tokens, use_remaining_window=self.uses_model_card,
            on_content=on_content if self.config.get("structured_output") in {"json_schema", "structural_tag"} else None,
            temperature=temperature,
        )
