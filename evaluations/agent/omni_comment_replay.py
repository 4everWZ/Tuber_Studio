"""Probe explicit owner assignments with the configured gateway and an in-memory fake platform."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from tests.support.fake_bilibili import BV
from tests.support.fake_comment_assignment import Channel, owner_message
from tuber_studio.app import create_app
from tuber_studio.core.config import Settings, operation_profile
from tuber_studio.core.store import editable_character
from tuber_studio.infra.inference.api_providers import APIProvider

from .omni_chat_loop import ROOT, connection


async def run(env):
    config = connection(env)
    if not config:
        return {"status": "skipped", "reason": "missing_studio_service_configuration"}
    root, token = config
    scratch = ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="owner-comment-", dir=scratch) as directory:
        settings = Settings(root=ROOT, runtime=Path(directory))
        adapter = Channel()
        app = create_app(settings, adapter=adapter)
        async with app.router.lifespan_context(app):
            state = app.state
            state.browsing.read_interval = 0
            state.store.replace_character(editable_character(state.runtime.character) | {
                "bilibili_owner": {"uid": "20", "name": "号主"},
            })
            cfg = settings.data["omni"] | {
                "kind": "openai_compatible", "base_url": root + "/v1",
                "model": env.get("OMNI_MODEL_ALIAS", "omni-default"), "context_source": "model_card",
                "prompt_token_endpoint": True, "structured_output": "structural_tag",
                "responses_model": env.get("OMNI_LLM_MODEL_ALIAS", "llm-default"),
            }
            operations = APIProvider(operation_profile(cfg), token, background=True)
            previous = state.runtime.operation_llm
            state.runtime.operation_llm = operations
            try:
                with (
                    patch.object(state.bilibili_account, "display_account_id", lambda: adapter.account),
                    patch.object(state.bilibili_account, "account_id", adapter.self_uid),
                    patch.object(state.bilibili_account, "credentials", {"sessdata": "test", "csrf": "test"}),
                ):
                    return await exercise(state, adapter, operations)
            finally:
                state.runtime.operation_llm = previous
                await operations.close()


async def exercise(state, adapter, provider):
    assert state.browsing.adapter is adapter and state.bilibili_account.adapter is adapter
    row = {"account_id": adapter.account, "character_id": state.runtime.character["id"]}
    material = {
        "metadata": await adapter.video_metadata(BV), "coverage": "all_available_cc",
        "parts": [{"cid": "11", "coverage": {"complete": True}, "segments": [
            {"id": "0", "start": 0, "end": 10, "text": "鸡蛋在浓盐水中浮起来了"},
            {"id": "1", "start": 10, "end": 20, "text": "换成清水，鸡蛋又沉到了杯底"},
            {"id": "2", "start": 20, "end": 30, "text": "片尾这段由猫担任摄影师，它真的按了录制键"},
        ]}],
    }
    state.browsing.repo.save_watch_evidence(row, BV, {"material": material})
    probes = [
        ("compose", "写条评论", "held"),
        ("first", "发条评论「盐浓到能把鸡蛋托起来，真神奇」，顺便 @我", "published"),
        ("repeat", "发条评论「鸡蛋能漂在浓盐水上，太神奇了」", "held"),
        ("ambiguous", "发条评论「这段我还得再想想」", "held"),
        ("independent", "发条评论「竟然是猫按的录制键，摄影师的工资是猫条吗？」", "published"),
        ("supplement", "发条评论「刚才只说了浮起来，换成清水后又沉回杯底了」", "pending_review"),
    ]
    results = []
    decisions = []
    model_call = state.operator_chat.transport._model

    async def observe(instruction, data, model, **kwargs):
        answer = await model_call(instruction, data, model, **kwargs)
        claim = answer if "comment" in data else answer.topic
        decisions.append({
            "relation": claim.relation if claim else None,
            "segment": [s["id"] for s in data["segments"] if claim and claim.quote and claim.quote in s["text"]],
        })
        return answer

    state.operator_chat.transport._model = observe
    for scenario, action, expected in probes:
        turn = owner_message(f"去 {BV} 下面{action}")
        before = len(adapter.sent)
        count = len(decisions)
        result = await state.operator_chat.send(turn)
        receipt = result.get("tool_receipt") or {}
        repeat = await state.operator_chat.send(turn)
        saved = state.store.one(
            "SELECT kind,json_extract(target,'$.topic.relation') AS relation FROM browsing_intents WHERE id=?",
            (receipt.get("intent_id"),),
        )
        observed = decisions[-1] if len(decisions) > count else {}
        status = receipt.get("status")
        valid = (provider.last_finish_reason == "stop" and status == expected
                 and len(adapter.sent) - before == int(expected == "published")
                 and repeat.get("tool_receipt") == receipt)
        if scenario in {"first", "independent", "supplement"}:
            valid = valid and observed.get("segment") == [{"first": "0", "independent": "2", "supplement": "1"}[scenario]]
        if scenario in {"repeat", "ambiguous"}:
            valid = valid and observed.get("relation") == {"repeat": "same", "ambiguous": "uncertain"}[scenario]
        if scenario == "first":
            valid = valid and receipt.get("mention_verified") and bool(saved and saved["relation"] == "independent")
        if scenario == "supplement":
            valid = valid and bool(saved and saved["kind"] == "reply_public" and saved["relation"] == "supplement")
        results.append({
            "decision": observed, "scenario": scenario, "status": status, "passed": bool(valid), "stored": saved,
            "finish": provider.last_finish_reason, "output_tokens": provider.last_usage.get("completion_tokens"),
            "simulated_writes": len(adapter.sent) - before,
        })
        if not valid and scenario in {"first", "repeat", "ambiguous"}:
            break
    return {"status": "passed" if all(r["passed"] for r in results) else "diagnostic", "results": results}


if __name__ == "__main__":
    try:
        outcome = asyncio.run(run(os.environ))
        print(json.dumps(outcome, ensure_ascii=False))
        if outcome["status"] == "diagnostic":
            raise SystemExit(1)
    except Exception as error:
        print(json.dumps({"status": "error", "kind": type(error).__name__}))
        raise SystemExit(1) from None
