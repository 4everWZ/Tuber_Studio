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


def _same_video_comments():
    # Match the public read schema. Comment coordinates and account IDs are independent.
    resource = "BV00TEST1234"
    for number, uid, author, text in (
        ("42", "71", "小林", "谋士每次抬手都用小指按住袖口，手腕一点都没露。"),
        ("43", "72", "阿青", "换个镜头就穿帮了，手腕上居然有块电子表。"),
    ):
        yield {
            "id": f"comment:{resource}:{number}:{number}", "type": "public_comment", "fictional": False,
            "text": text, "source_url": f"https://www.bilibili.com/video/{resource}#reply{number}",
            "reference": {"resource": resource, "comment_id": number, "thread_id": number,
                          "author_name": author, "author_uid": uid},
            "participants": [{"uid": uid, "name": author}],
        }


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
        scenario = env.get("DYNAMIC_REPLAY_SCENARIO", "paper_whale")
        if scenario not in {"paper_whale", "two_comments"}:
            raise ValueError("Unknown synthetic scenario")
        if budget := env.get("DYNAMIC_REPLAY_OPERATIONS_MAX_TOKENS"):
            settings.data["omni"]["operations_max_tokens"] = int(budget)
            settings._validate()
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
                calls.append({"error": type(exc).__name__, "usage": getattr(exc, "usage", None),
                              "http_status": getattr(getattr(exc, "response", None), "status_code", None)})
                raise
            calls.append({"tools": [{"name": call.name, "argument_keys": sorted(call.arguments)}
                                    for call in turn.calls], "has_text": bool(turn.text),
                          "output_tokens": (turn.raw.get("usage") or {}).get("output_tokens")})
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
        if scenario == "two_comments":
            runtime.account.display_account_id = lambda: "900"
            sources = list(_same_video_comments())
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
                continuation = decision.get("continuation") or {}
                if (env.get("DYNAMIC_REPLAY_RESUME") == "1" and continuation.get("can_resume")
                        and (continuation.get("feedback") or {}).get("kind") == "capacity"):
                    resumed = await dynamics.resume_continuation(
                        f"generation:{decision['id']}", continuation["id"],
                    )
                    if resumed["decision"]["id"] != decision["id"]:
                        raise ValueError("Replay resumed a different decision")
                    decision = resumed["decision"]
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
        result.update(
            scenario=scenario, operations_max_tokens=settings.data["omni"]["operations_max_tokens"],
            outgoing_links=len((post or {}).get("outgoing_links", [])),
            bound_mentions=len((post or {}).get("mentions", [])),
            contains_uid=bool(re.search(r"UID\s*[:：]?\s*\d+", text, re.I)),
            contains_at="@" in text or "＠" in text,
            draft_error=(post or {}).get("error"),
        )
        if scenario == "two_comments":
            result["status"] = "diagnostic"
            if (post and post["status"] == "pending_review" and not result["decision_error"]
                    and result["saved_sources_valid"] and not post["error"]
                    and set(post["source_ids"]) == {item["id"] for item in sources}
                    and result["outgoing_links"] == 1 and result["bound_mentions"] == 0 and not writes["n"]
                    and not result["contains_uid"] and not result["contains_at"]):
                result["status"] = "passed"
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
