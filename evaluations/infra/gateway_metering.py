"""Opt-in Studio gateway verification. Synthetic requests only, no app, accounts, or business DB."""

import argparse
import asyncio
import base64
import io
import json
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from tuber_studio.core.meter import GenerationMeter
from tuber_studio.core.store import Store
from tuber_studio.infra.inference.api_providers import create_chat_llm, create_llm, create_operation_llm
from tuber_studio.infra.inference.http_api import response_json
from tuber_studio.infra.inference.reasoning import effort_scope
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.operations.kernel.repository import BrowsingRepository

SCHEMA = {
    "type": "object", "properties": {"answer": {"type": "integer"}},
    "required": ["answer"], "additionalProperties": False,
}
TEXT = [{"role": "user", "content": "只回答数字 42。"}]
TOOL = {
    "type": "function", "name": "read_counter", "description": "查询计数",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False, "required": []},
}


class UnexpectedToolAnswer(ValueError):
    """The tool completed but the model did not repeat its synthetic result."""


class Ledger:
    """Check each generation against a real, disposable preview round."""

    def __init__(self, path):
        self.store = Store(path, [])
        self.repo = BrowsingRepository(self.store)
        row, _ = self.repo.create_round(
            "synthetic", {"id": "isolated", "version": 1}, BrowsingPolicy().model_dump(mode="json"), 0, True,
        )
        self.identity = row["id"]
        self.previous = self.budget()

    def budget(self):
        return self.repo.round(self.identity)["budget"]

    def check(self, expected, usage):
        budget = self.budget()
        charged = {key: value - self.previous[key] for key, value in budget.items()}
        self.previous = budget
        actual = usage.get("prompt_tokens", usage.get("input_tokens"))
        output = usage.get("completion_tokens", usage.get("output_tokens"))
        print(json.dumps({"count": expected, "actual": actual, "charged": charged["input_tokens"],
                          "output": output, "charged_output": charged["output_tokens"]}), flush=True)
        assert charged["model_calls"] == 1
        assert expected == actual == charged["input_tokens"] and actual > 0
        assert output == charged["output_tokens"] and output > 0


def picture():
    buffer = io.BytesIO()
    Image.new("RGB", (224, 224), (235, 16, 12)).save(buffer, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    return [{"role": "user", "content": [
        {"type": "text", "text": "画面主色是什么？红色只回答1，蓝色回答2，绿色回答3。"},
        {"type": "image_url", "image_url": {"url": uri}},
    ]}]


async def evaluate(settings):
    results = {}
    async with AsyncExitStack() as stack:
        path = Path(stack.enter_context(TemporaryDirectory())) / "meter.sqlite3"
        ledger = Ledger(path)
        database = await stack.enter_async_context(AsyncExitStack())
        database.callback(ledger.store.close)
        foreground = create_chat_llm(settings)
        actor = create_operation_llm(settings)
        live = create_llm(settings)
        tools = ResponsesClient.from_settings(settings)
        for client in (foreground, actor, live, tools):
            stack.push_async_callback(client.close)
        levels = await tools.reasoning_levels()
        print(json.dumps({"window": await tools.context_window(), "efforts": levels}), flush=True)

        async def run(name, call, *, expected_calls=1):
            ledger.previous = ledger.budget()
            count = ledger.previous["model_calls"]
            print(name, flush=True)
            try:
                with GenerationMeter(ledger.repo, ledger.identity):
                    await call()
                assert ledger.budget()["model_calls"] - count == expected_calls
            except Exception as error:
                # No URL, prompt, raw response, request identifier or credentials.
                status = getattr(getattr(error, "response", None), "status_code", None)
                results[name] = [type(error).__name__, status]
            else:
                results[name] = "ok"

        async def text(provider, messages, expected, *, stream=False):
            parts = []
            count = await provider.count_tokens(messages)
            result = await provider.generate_text(messages, max_tokens=768, on_content=parts.append if stream else None)
            ledger.check(count, provider.last_usage)
            assert expected in result and (not stream or "".join(parts).strip() == result.strip())

        async def structured(provider, messages, expected, *, stream=False, thinking=True):
            parts = []
            if thinking:
                count = await provider.count_json_tokens(messages, SCHEMA, max_tokens=768)
            else:
                rendered = provider.prepare_json_messages(messages, SCHEMA, max_tokens=768)
                count = await provider.count_tokens(rendered, schema=SCHEMA, enable_thinking=False)
            result = await provider.generate_json(
                messages, SCHEMA, max_tokens=768, enable_thinking=thinking, on_content=parts.append if stream else None,
            )
            ledger.check(count, provider.last_usage)
            assert result == {"answer": expected}
            if stream:
                assert json.loads("".join(parts)) == result

        async def measure(items, options):
            payloads = []

            async def observe(request):
                if request.url.path.endswith("/responses/prompt_tokens"):
                    payloads.append(json.loads(request.content))

            hooks = tools.client.event_hooks["request"]
            hooks.append(observe)
            try:
                measured = await tools.count_input_tokens(items, **options)
            finally:
                hooks.remove(observe)
            (payload,) = payloads
            standard = await response_json(tools.client, "POST", "responses/input_tokens", payload=payload)
            assert measured == standard["input_tokens"]
            return measured

        async def function():
            items = [{"role": "user", "content": "调用计数工具查询数字，只回答工具返回的数字。"}]
            options = dict(tools=[TOOL], tool_choice="required", max_output_tokens=768,
                           parallel_tool_calls=False, store=True)
            initial = await measure(items, options)
            turn = await tools.create(items, **options)
            ledger.check(initial, turn.raw["usage"])
            assert len(turn.calls) == 1 and turn.calls[0].name == TOOL["name"]
            key = turn.calls[0].call_id
            items[:] = [{"type": "function_call_output", "call_id": key, "output": "37"}]
            follow = dict(tools=[TOOL], tool_choice="none", max_output_tokens=768, store=False)
            measured = await measure(items, dict(follow, previous_response_id=turn.id))
            answer = await tools.submit_results(turn, {key: "37"}, **follow)
            ledger.check(measured, answer.raw["usage"])
            if "37" not in answer.text:
                raise UnexpectedToolAnswer

        image = picture()
        await run("chat-stream", lambda: text(foreground, TEXT, "42", stream=True))
        await run("live-text", lambda: text(live, TEXT, "42"))
        await run("decision", lambda: structured(actor, TEXT, 42))
        await run("explicit-off", lambda: structured(actor, TEXT, 42, thinking=False))
        await run("operations-image", lambda: structured(actor, image, 1))
        await run("live-image", lambda: structured(live, image, 1))
        await run("chat-image-stream", lambda: structured(foreground, image, 1, stream=True))
        await run("chat-image-text", lambda: text(foreground, image, "1", stream=True))
        with effort_scope("medium" if "medium" in levels else "high"):
            await run("tool-continuation", function, expected_calls=2)
        final = ledger.budget()
        await database.aclose()
        reopened = Store(path, [])
        try:
            persisted = BrowsingRepository(reopened).round(ledger.identity)["budget"]
            assert persisted == final
            print(json.dumps({"persisted": persisted}), flush=True)
        finally:
            reopened.close()
    print(json.dumps(results), flush=True)
    return all(result == "ok" for result in results.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", action="store_true", help="Use the deployed Core settings inside its container")
    args = parser.parse_args()
    if args.compose:
        from core_entrypoint import ComposeSettings as Settings
    else:
        from tuber_studio.core.config import Settings

    raise SystemExit(0 if asyncio.run(evaluate(Settings())) else 1)
