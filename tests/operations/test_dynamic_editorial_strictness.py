"""Strict Stage 1 rejection, empty-source gating, and single-recovery consistency tests."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponsesClient, ResponseTurn
from tuber_studio.operations.channels.dynamics.editorial import DYNAMIC_EDITORIAL_TOOL

ACCOUNT = "100"
BV1 = "BV00STRC1001"


def _choose_action(name: str, **arguments) -> dict:
    return {
        "type": "function_call",
        "call_id": f"call-{name}",
        "name": "choose_action",
        "arguments": json.dumps({"action": {"name": name, "arguments": arguments}}, ensure_ascii=False),
    }


def _direct_call(name: str, **arguments) -> dict:
    return {
        "type": "function_call",
        "call_id": f"call-{name}",
        "name": name,
        "arguments": json.dumps(arguments, ensure_ascii=False),
    }


def _ok_response(output: list[dict], *, resp_id: str = "resp-1") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": resp_id,
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 120, "output_tokens": 48, "total_tokens": 168},
        },
    )


async def _attach_wire_client(browsing, handler) -> ResponsesClient:
    client = ResponsesClient(
        {"base_url": "http://127.0.0.1:8080/llm/v1", "model": "test-llm"},
        "token",
    )

    def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 300})
        return handler(request)

    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url="http://127.0.0.1:8080/llm/v1/",
        transport=httpx.MockTransport(dispatch),
    )
    browsing.runtime.operation_responses = client
    return client


def _configure(browsing, *, auto_publish: bool = True):
    dynamics = browsing.dynamics
    dynamics.account.display_account_id = lambda: ACCOUNT
    dynamics.account.credentials = {"sessdata": "test-sess", "csrf": "test-csrf"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=ACCOUNT, character=char)
    dynamics.store.set(
        "dynamic_policy",
        {
            "enabled": True,
            "auto_publish": auto_publish,
            "quiet_window_enabled": False,
            "evaluate_interval_seconds": 1800,
            "min_post_interval_seconds": 0,
            "max_posts_per_day": 0,
        },
    )
    return dynamics, char


def _seed_video(store, char_id: str, bvid: str, title: str, text: str) -> None:
    material = {
        "metadata": {"bvid": bvid, "title": title, "owner": "示例作者", "owner_uid": "7001", "parts": [{"cid": "101", "page": 1}]},
        "parts": [{"cid": "101", "segments": [{"start": 12, "text": text}]}],
    }
    store.execute(
        "INSERT OR REPLACE INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)",
        (ACCOUNT, char_id, bvid, dump(material), time.time() - 60),
    )


async def _async_val(value):
    return value


@pytest.mark.parametrize("with_sources", [False, True])
async def test_stage1_rejects_malformed_mixed_plaintext_and_legacy_outputs(browsing, monkeypatch, with_sources):
    dynamics, char = _configure(browsing, auto_publish=True)
    if with_sources:
        _seed_video(dynamics.store, char["id"], BV1, "测试片段", "水面反光细节")

    # 1. Protocol stub (SimpleNamespace) MUST expose ONLY decide_dynamic_editorial (no draft/web tools)
    #    and reject plain text, direct submit_dynamic_draft, direct skip_reply, mixed calls, or malformed args.
    bad_turns = (
        ResponseTurn("plain", (), "直接输出正文试图绕过一阶段。", {}),
        ResponseTurn("direct-draft", (FunctionCall("c1", "submit_dynamic_draft", {"content": "绕过正文", "sources": []}),), "", {}),
        ResponseTurn("direct-skip", (FunctionCall("c2", "skip_reply", {"reason": "no_interest"}),), "", {}),
        ResponseTurn(
            "mixed",
            (
                FunctionCall("c3", "decide_dynamic_editorial", {
                    "decision": "draft", "reason": "r", "source_ids": [], "angle": "a",
                    "opening_approach": "", "next_evaluation_seconds": 1800,
                }),
                FunctionCall("c4", "submit_dynamic_draft", {"content": "混在同一轮的正文", "sources": []}),
            ),
            "",
            {},
        ),
        ResponseTurn("malformed", (FunctionCall("c5", "decide_dynamic_editorial", {"decision": "draft", "reason": ""}),), "", {}),
    )
    for bad_turn in bad_turns:
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        seen_tools = []

        async def stub_create(_inputs, _turn=bad_turn, **options):
            seen_tools.append(([t["name"] for t in options["tools"]], options["tool_choice"]))
            return _turn

        dynamics.runtime.operation_responses = SimpleNamespace(create=stub_create)
        dec = await dynamics.evaluate(manual=False)
        assert seen_tools == [([DYNAMIC_EDITORIAL_TOOL["name"]], "required")]
        assert dec["action"] == "error" and dec["post_id"] is None

    # 2. Real ResponsesClient wire also rejects plain text on empty/non-empty sources (never becomes a draft).
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    wire_reqs = []

    def plain_wire(request: httpx.Request) -> httpx.Response:
        wire_reqs.append(json.loads(request.content))
        return _ok_response(
            [{"type": "message", "status": "completed", "role": "assistant",
              "content": [{"type": "output_text", "text": "线协议纯文本不应落稿。"}]}]
        )

    c_plain = await _attach_wire_client(browsing, plain_wire)
    try:
        dec_plain = await dynamics.evaluate(manual=False)
    finally:
        await c_plain.close()
    assert len(wire_reqs) == 1
    assert dec_plain["action"] == "error" and dec_plain["post_id"] is None

    # 3. Structured Stage 1 MUST reject legacy action=post payloads without `decision` (never bypass Stage 1).
    monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
    monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
    for bad_json in (
        {"action": "post", "reason": "绕过一阶段", "content": "试图绕过一阶段的正文。", "source_ids": [], "next_evaluation_seconds": 1800},
        {"action": "wait", "reason": "旧等待", "content": "", "source_ids": [], "next_evaluation_seconds": 1800},
        {"decision": "draft", "reason": "缺切入点", "source_ids": [], "angle": "", "opening_approach": "", "next_evaluation_seconds": 1800},
    ):
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        struct_calls = []

        async def bad_generate_json(messages, schema, *, max_tokens, _resp=bad_json):
            struct_calls.append(schema)
            return _resp

        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", bad_generate_json)
        dec = await dynamics.evaluate(manual=False)
        assert len(struct_calls) == 1 and "decision" in struct_calls[0]["properties"]
        assert dec["action"] == "error" and dec["post_id"] is None

    assert dynamics.store.one("SELECT COUNT(*) AS n FROM dynamic_posts")["n"] == 0


async def test_single_recovery_consistency_structured_and_legacy_checkpoint(browsing, monkeypatch):
    dynamics, char = _configure(browsing, auto_publish=False)
    excerpt = "潮汐叶片在退潮时反向转动"
    _seed_video(dynamics.store, char["id"], BV1, "潮汐叶片", excerpt)

    # 1. Structured Stage 1 succeeds -> Stage 2 drops -> resume calls Stage 2 ONLY (never re-runs Stage 1).
    monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
    monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
    struct_calls = []

    async def scripted_struct(messages, schema, *, max_tokens):
        is_stage1 = "decision" in (schema.get("properties") or {})
        struct_calls.append("stage1" if is_stage1 else "stage2")
        if is_stage1:
            return {
                "decision": "draft",
                "reason": "反向转动的物理反差有意思",
                "source_ids": [f"video:{BV1}"],
                "angle": "单写退潮时反向转动",
                "opening_approach": "direct_detail",
                "next_evaluation_seconds": 1800,
            }
        if len(struct_calls) == 2:
            raise httpx.ConnectError("transient structured Stage 2 failure")
        return {
            "action": "post",
            "reason": "分享近期经历与互动",
            "content": "退潮时叶片反向转动照样发电，双向借力的设计很利落。",
            "source_ids": [f"video:{BV1}"],
            "points": [{"text": "退潮时叶片反向转动", "source_ids": [f"video:{BV1}"]}],
            "next_evaluation_seconds": 1800,
        }

    monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", scripted_struct)
    paused = await dynamics.evaluate(manual=False)
    assert paused["status"] == "checkpoint" and paused["post_id"] is None
    assert paused["editorial_intent"]["decision"] == "draft"
    resumed = await dynamics.resume_continuation(f"generation:{paused['id']}", paused["generation_continuation_id"])
    assert struct_calls == ["stage1", "stage2", "stage2"]
    assert resumed["decision"]["post_id"] is not None
    assert resumed["decision"]["reason"] == "反向转动的物理反差有意思"

    # 2. Valid pre-upgrade legacy native checkpoint (saved Stage 2 rounds, no editorial_gate step)
    #    resumes cleanly without calling Stage 1.
    dynamics.store.execute("DELETE FROM dynamic_posts")
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    legacy_calls = []

    def handle_legacy_resume(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        legacy_calls.append(body)
        if len(legacy_calls) == 1:
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="先进入起草",
                        source_ids=[f"video:{BV1}"],
                        angle="单写反向转动",
                        opening_approach="",
                        next_evaluation_seconds=1800,
                    )
                ]
            )
        if len(legacy_calls) == 2:
            return _ok_response([_direct_call("search_web", query="潮汐叶片")])
        if len(legacy_calls) == 3:
            raise httpx.ConnectError("interrupt after round 1 tool call")
        return _ok_response(
            [
                _direct_call(
                    "submit_dynamic_draft",
                    disposition="post",
                    content="退潮时叶片反向转动照样稳稳发电。",
                    sources=[{"source_id": f"video:{BV1}", "source_excerpt": excerpt, "caption_excerpt": "反向转动"}],
                )
            ]
        )

    monkeypatch.setattr("tuber_studio.operations.kernel.tools.search_public_web", lambda _q: _async_val(["https://example.org/t"]))
    monkeypatch.setattr("tuber_studio.operations.kernel.tools.fetch_excerpt", lambda url, **_kw: _async_val({"url": url, "title": "t", "excerpt": "e"}))
    c_leg = await _attach_wire_client(browsing, handle_legacy_resume)
    try:
        interrupted = await dynamics.evaluate(manual=False)
        cid = interrupted["generation_continuation_id"]
        assert interrupted["status"] == "checkpoint"
        dynamics.store.execute(
            "DELETE FROM operation_continuation_steps WHERE continuation_id=? AND phase='editorial_gate'",
            (cid,),
        )
        resumed_leg = await dynamics.resume_continuation(f"generation:{interrupted['id']}", cid)
    finally:
        await c_leg.close()

    assert len(legacy_calls) == 4
    assert "submit_dynamic_draft" in {t["name"] for t in legacy_calls[3]["tools"]}
    assert DYNAMIC_EDITORIAL_TOOL["name"] not in {t["name"] for t in legacy_calls[3]["tools"]}
    assert resumed_leg["decision"]["post_id"] is not None


async def test_resume_after_saved_wait_never_calls_drafter(browsing, monkeypatch):
    from tuber_studio.operations.channels.dynamics import editorial

    dynamics, char = _configure(browsing, auto_publish=False)
    _seed_video(dynamics.store, char["id"], BV1, "潮汐叶片", "潮汐叶片在退潮时反向转动")
    monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
    monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
    stages = []

    async def intent_only(messages, schema, *, max_tokens):
        stages.append("decision" in schema["properties"])
        return {
            "decision": "wait",
            "reason": "还没想好",
            "source_ids": [],
            "angle": "",
            "opening_approach": "",
            "next_evaluation_seconds": 1800,
        }

    save = editorial.save_editorial_checkpoint

    def interrupt_after_save(*args):
        save(*args)
        raise httpx.ConnectError("interrupted after durable decision")

    monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", intent_only)
    monkeypatch.setattr(editorial, "save_editorial_checkpoint", interrupt_after_save)
    paused = await dynamics.evaluate(manual=False)
    assert paused["status"] == "checkpoint"
    resumed = await dynamics.resume_continuation(
        f"generation:{paused['id']}", paused["generation_continuation_id"]
    )
    assert stages == [True]
    assert resumed["decision"]["action"] == "wait"
    assert resumed["decision"]["post_id"] is None
