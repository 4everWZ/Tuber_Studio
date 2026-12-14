"""One isolated native dynamic draft; synthetic sources, no platform or tool calls."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path

from tuber_studio.app import create_app
from tuber_studio.core.config import Settings, operation_profile
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.channels.dynamics.turns import evaluate_native_dynamic
from tuber_studio.operations.kernel.tools import OperationToolSession
from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY
from tuber_studio.persona.memory.fictional_life import FictionalLifeService

from .omni_chat_loop import ROOT, connection


async def run(env):
    config = connection(env)
    if config is None:
        return {"status": "skipped", "reason": "missing_studio_service_configuration"}
    root, token = config
    scratch = ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    async with AsyncExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="omni-dynamic-", dir=scratch)))
        settings = Settings(root=ROOT, runtime=directory)
        app = create_app(settings, adapter=object())
        store, runtime, dynamics = app.state.store, app.state.runtime, app.state.dynamics
        stack.callback(store.close)
        cfg = {"kind": "openai_compatible", "base_url": root + "/v1",
               "model": env.get("OMNI_MODEL_ALIAS", "omni-default"), "context_source": "model_card",
               "prompt_token_endpoint": True, "structured_output": "structural_tag", "max_tokens": 4096,
               "responses_model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default")}
        operations = APIProvider(operation_profile(cfg), token, background=True)
        stack.push_async_callback(operations.close)
        responses = await stack.enter_async_context(ResponsesClient(
            {"base_url": root + "/llm/v1", "model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default")}, token))
        runtime.operation_llm = operations
        runtime.operation_responses = responses
        char = runtime.character
        life = runtime.fictional_life = FictionalLifeService(store)
        store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)

        async def seeded_story(_):
            return {"event": "窗台纸鲸的尾巴折坏了，我用旧纸把它小心修好。", "next_intent": ""}

        await life.advance(account_id="synthetic", character=char, now=datetime(2026, 12, 22, 4, tzinfo=UTC),
                           timezone="Asia/Shanghai", generator=seeded_story, still_authorized=lambda: True)
        stories = life.public_sources(char["id"], char["version"], account_id="synthetic")
        sources = stories + [{"id": "synthetic-comment", "type": "public_comment", "fictional": False,
                              "text": "合成观众留言：纸鲸的尾巴看起来像小扇子。",
                              "original_comment": {"id": "synthetic", "author_name": "小林",
                                                   "author_uid": "synthetic", "text": "纸鲸的尾巴看起来像小扇子。"}}]
        original_execute = OperationToolSession.execute

        async def deny_tools(*args, **kwargs):
            raise PermissionError("offline_replay_tool_disabled")

        OperationToolSession.execute = deny_tools
        try:
            async with asyncio.timeout(300):
                decision, _ = await evaluate_native_dynamic(
                    dynamics, char=char, evaluation_account="synthetic", recent_posts=[], related_posts=[],
                    public_sources=sources, unified_public=[], current_time="2026-12-22T12:00:00+08:00",
                    history_allowed=False,
                )
        finally:
            OperationToolSession.execute = original_execute
        text = decision.get("content") or ""
        return {"status": "passed" if decision.get("action") == "post" and decision.get("source_ids") else "diagnostic",
                "action": decision.get("action"), "draft": text,
                "references_supplied_source": bool(decision.get("source_ids")),
                "source_ids": decision.get("source_ids", []),
                "contains_operational_counts": bool(re.search(r"(?:观看|评论|发布|粉丝|点赞).{0,6}\d+", text)),
                "platform_writes": 0, "external_tool_calls": 0}


def main():
    try:
        result = asyncio.run(run(os.environ))
    except Exception as exc:
        result = {"status": "failed", "category": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
