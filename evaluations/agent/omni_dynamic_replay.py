"""One isolated native dynamic draft; synthetic sources, no platform or tool calls."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from contextlib import AsyncExitStack, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from tuber_studio.app import create_app
from tuber_studio.core.config import Settings, operation_profile
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.responses_provider import ResponsesClient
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
        # The isolated temporary store has one writer. Avoid retaining a Windows
        # lock handle beyond the lifetime of the temporary directory.
        from tuber_studio.app import factory
        acquire = factory.acquire_business_writer
        factory.acquire_business_writer = lambda _: nullcontext()
        try:
            app = create_app(settings, adapter=object())
        finally:
            factory.acquire_business_writer = acquire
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
        calls = []
        create_response = responses.create

        async def observed_response(*args, **kwargs):
            try:
                turn = await create_response(*args, **kwargs)
            except Exception as exc:
                calls.append({"error": type(exc).__name__,
                              "http_status": getattr(getattr(exc, "response", None), "status_code", None)})
                raise
            calls.append({"tools": [{"name": call.name, "argument_keys": sorted(call.arguments)}
                                    for call in turn.calls], "has_text": bool(turn.text)})
            return turn

        responses.create = observed_response
        runtime.operation_llm = operations
        runtime.operation_responses = responses
        char = runtime.character
        life = runtime.fictional_life = FictionalLifeService(store)
        store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
        store.set("illustration_policy", {"use_memes": False, "generate_images": False})
        runtime.account.display_account_id = lambda: "synthetic"

        async def seeded_story(_):
            return {"event": "窗台纸鲸的尾巴折坏了，我用旧纸把它小心修好。", "next_intent": ""}

        await life.advance(account_id="synthetic", character=char, now=datetime(2026, 12, 22, 4, tzinfo=UTC),
                           timezone="Asia/Shanghai", generator=seeded_story, still_authorized=lambda: True)
        stories = life.public_sources(char["id"], char["version"], account_id="synthetic")
        comment_id = "comment:BV0000000000:42:42"
        sources = stories + [{"id": comment_id, "type": "public_comment", "fictional": False,
                              "text": "合成观众留言：纸鲸的尾巴看起来像小扇子。",
                              "source_url": "https://www.bilibili.com/video/BV0000000000/#reply42",
                              "reference": {"resource": "BV0000000000", "comment_id": "42", "root_id": "42"},
                              "original_comment": {"id": "42", "author_name": "小林",
                                                   "author_uid": "20", "text": "纸鲸的尾巴看起来像小扇子。"}}]
        dynamics._sources = lambda *, bound_ids=(), query=None: [
            source for source in sources if not bound_ids or source["id"] in bound_ids
        ]
        original_execute = OperationToolSession.execute

        async def deny_tools(session, name, arguments):
            if name in {"submit_dynamic_draft", "skip_reply"}:
                return await original_execute(session, name, arguments)
            raise PermissionError("offline_replay_tool_disabled")

        OperationToolSession.execute = deny_tools
        exceptions = []

        def trace(frame, event, arg):
            if (event == "exception" and "tuber_studio" in frame.f_code.co_filename
                    and arg[0].__name__ not in {"GeneratorExit", "StopIteration", "StopAsyncIteration"}):
                exceptions.append({"function": frame.f_code.co_name, "line": frame.f_lineno,
                                   "type": arg[0].__name__})
            return trace

        try:
            sys.settrace(trace)
            async with asyncio.timeout(300):
                decision = await dynamics.evaluate(manual=True)
        finally:
            sys.settrace(None)
            OperationToolSession.execute = original_execute
        post = dynamics._post(decision["post_id"]) if decision.get("post_id") else None
        text = (post or {}).get("content") or ""
        writes = store.one("SELECT COUNT(*) AS n FROM account_writes") if store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_writes'") else {"n": 0}
        continuations = store.all("SELECT id,state,feedback FROM operation_continuations ORDER BY created_at")
        checkpoints = []
        for item in continuations:
            saved = runtime.continuations.native_checkpoint(item["id"])
            checkpoints.append({"state": item["state"], "feedback": json.loads(item["feedback"]),
                                "rounds": [{"calls": [{"name": call.get("name"),
                                                        "argument_keys": sorted((call.get("arguments") or {}).keys())}
                                                       for call in row.get("calls", [])],
                                            "result_count": len(row.get("results", {}))}
                                           for row in (saved or {}).get("rounds", [])]})
        result = {"status": "passed" if post and comment_id in post.get("source_ids", []) else "diagnostic",
                "action": decision.get("action"), "draft": text,
                "references_supplied_source": bool(post and post.get("source_ids")),
                "source_ids": (post or {}).get("source_ids", []),
                "context_sources": json.loads((post or {}).get("context_sources") or "[]"),
                "link_source_ids": ((post or {}).get("presentation") or {}).get("link_source_ids", []),
                "saved_sources_valid": dynamics._valid_sources(post) if post else False,
                "decision_reason": decision.get("reason"), "decision_error": decision.get("error"),
                "responses_calls": calls, "exception_sites": exceptions[-8:],
                "checkpoints": checkpoints,
                "contains_operational_counts": bool(re.search(r"(?:观看|评论|发布|粉丝|点赞).{0,6}\d+", text)),
                "platform_writes": writes["n"], "external_tool_calls": 0}
        return result


def main():
    try:
        result = asyncio.run(run(os.environ))
    except Exception as exc:
        result = {"status": "failed", "category": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
