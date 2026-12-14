"""Isolated real-gateway continuity replay. No platform clients or business database.

Run with `uv run --locked python -m evaluations.agent.omni_continuity_replay`.
Provide OMNI_GATEWAY_URL and OMNI_STUDIO_TOKEN or OMNI_CORE_TOKEN_FILE. Input is
synthetic; all tools are in-memory reads and the SQLite store is temporary.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from tuber_studio.core.config import chat_profile, operation_profile
from tuber_studio.core.store import Store
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.persona.context.manager import ContextManager
from tuber_studio.persona.memory.fictional_life import FictionalLifeService, LifeProposal

from .omni_chat_loop import ROOT, connection


async def exercise(store, omni, operations, responses):
    character = {"id": "synthetic", "version": 1, "name": "小舟"}
    settings = SimpleNamespace(data={"omni": omni.config})
    manager = ContextManager(settings, store, omni)
    head = [{"role": "system", "content": "你在合成的私人对话中回答问题，按原始对话回忆。"}]
    turns = [[{"role": "user", "content": "记住：梨木画框放在侧厅的蓝色架子上。"},
              {"role": "assistant", "content": "记下了。"}]]
    turns += [[{"role": "user", "content": f"第 {i} 轮，谈谈今天的天气。"},
               {"role": "assistant", "content": "天气平和。"}] for i in range(1, 321)]
    tail = [{"role": "user", "content": "最早说的梨木画框放在哪里？"}]
    # This explicit per-request business budget is lower than the reported model capacity.
    # It exercises the real production compactor without claiming a smaller server window.
    await omni.ensure_capacity()
    if omni.capacity_window < 3500:
        raise ValueError("reported_window_below_replay_budget")
    await manager.prepare_transcript("replay:front", character, head, turns[:160], tail,
                                     provider=omni, output_tokens=512, context_tokens=3500)
    packet = await manager.prepare_transcript("replay:front", character, head, turns, tail,
                                               provider=omni, output_tokens=512, context_tokens=3500)
    answer = await omni.generate_text(packet, max_tokens=512)
    window = manager.existing("replay:front", character)
    report = {"front_recall": "侧厅" in answer and ("蓝" in answer or "架" in answer),
              "front_turns": len(turns), "front_input_tokens": window["input_tokens"],
              "front_compactions": window["compact_count"], "front_test_budget": 3500,
              "front_reported_capacity": omni.capacity_window}

    life = FictionalLifeService(store)
    seen = []

    async def generate(material):
        seen.append(material)
        return await operations.generate_json([
            {"role": "system", "content": "根据角色设定和日历构思虚构故事。可以选择无事发生。"
             "返回 event 和 next_intent，前者是本时段事件，后者是以后可能继续的意图。"},
            {"role": "user", "content": json.dumps(material, ensure_ascii=False)},
        ], LifeProposal.model_json_schema(), max_tokens=1024)

    start = datetime(2026, 12, 22, 4, tzinfo=UTC)
    life_char = character | {"core": {"identity": "喜欢画画的虚构鲸鱼"}, "lore": []}
    outcomes = []
    first_intent = None
    for date in (start, start + timedelta(days=1)):
        try:
            row = await life.advance(account_id="replay", character=life_char, now=date,
                timezone="Asia/Shanghai", generator=generate, still_authorized=lambda: True)
            outcomes.append("event" if row["event_id"] else "no_event")
            if first_intent is None:
                first_intent = row["next_intent"]
        except Exception as exc:
            outcomes.append("failed:" + type(exc).__name__)
    report["life_days"] = outcomes
    report["life_prior_intent_passed"] = len(seen) == 2 and seen[1]["previous_intent"] == first_intent
    report["life_first_had_calendar_source"] = bool(seen and seen[0]["opportunities"])

    def definition(name):
        return {"type": "function", "name": name, "description": "读取隔离回放中的模拟状态",
                "strict": True, "parameters": {"type": "object", "additionalProperties": False,
                "properties": {}, "required": []}}

    items = [{"role": "user", "content": "依次查看运营状态和直播状态，然后回答。"}]
    ids = []
    for name, result in (("operation_status", {"state": "off"}), ("live_status", {"state": "stopped"})):
        opts = {"tools": [definition(name)], "tool_choice": "required", "store": False,
                "max_output_tokens": 1024}
        prepared = await manager.prepare_responses("replay:tools", character, responses, items, opts)
        turn = await responses.create(prepared, **opts)
        if len(turn.calls) != 1 or turn.calls[0].name != name:
            raise ValueError("unexpected_mock_tool")
        call = turn.calls[0]
        ids.append(call.call_id)
        items.extend([{"type": "function_call", "call_id": call.call_id, "name": name,
                       "arguments": json.dumps(call.arguments, ensure_ascii=False)},
                      {"type": "function_call_output", "call_id": call.call_id,
                       "output": json.dumps(result)}])
    final_opts = {"tools": [], "store": False, "max_output_tokens": 1024}
    prepared = await manager.prepare_responses("replay:tools", character, responses, items, final_opts)
    final = await responses.create(prepared, **final_opts)
    report["tool_rounds"] = len(ids)
    report["tool_ids_distinct"] = len(set(ids)) == 2
    report["tool_final_nonempty"] = bool(final.text)
    report["platform_writes"] = 0
    report["status"] = "passed" if (report["front_recall"] and report["front_compactions"] >= 2
                                     and report["life_prior_intent_passed"]
                                     and report["life_first_had_calendar_source"] and report["tool_ids_distinct"]
                                     and report["tool_final_nonempty"] and all(
                                         not item.startswith("failed:") for item in outcomes)) else "diagnostic"
    return report


async def run(env):
    config = connection(env)
    if config is None:
        return {"status": "skipped", "reason": "missing_studio_service_configuration"}
    root, token = config
    scratch = ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    async with AsyncExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="omni-continuity-", dir=scratch))
        store = Store(Path(directory) / "rehearsal.sqlite3", [])
        stack.callback(store.close)
        cfg = {"kind": "openai_compatible", "base_url": root + "/v1",
               "model": env.get("OMNI_MODEL_ALIAS", "omni-default"), "context_source": "model_card",
               "prompt_token_endpoint": True, "structured_output": "structural_tag", "max_tokens": 4096}
        omni = APIProvider(chat_profile(cfg | {"responses_model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default")}), token)
        operations = APIProvider(operation_profile(cfg | {"responses_model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default")}),
                                 token, background=True)
        stack.push_async_callback(omni.close)
        stack.push_async_callback(operations.close)
        responses = await stack.enter_async_context(ResponsesClient(
            {"base_url": root + "/llm/v1", "model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default")}, token))
        async with asyncio.timeout(600):
            return await exercise(store, omni, operations, responses)


def main():
    try:
        result = asyncio.run(run(os.environ))
    except Exception as exc:
        result = {"status": "failed", "category": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
