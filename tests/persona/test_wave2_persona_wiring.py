"""Focused unit tests for Wave 2 persona-runtime, ContextTree, identity, and chat transport wiring."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from uuid import uuid4

import httpx

from tuber_studio.agent.chat import front_dialogue, l2_bridge
from tuber_studio.app import create_app
from tuber_studio.core.config import ROOT
from tuber_studio.core.identity import resolve_actor_identity
from tuber_studio.persona.context.tree import (
    append_branch_turn,
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_dm_session_branch,
    fork_owner_chat_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
)
from tuber_studio.persona.runtime import (
    AffectRingBuffer,
    NeutralObserverService,
    ObserverSettings,
    PersonaPromptCompiler,
)

_FLOAT_RE = re.compile(r"(?<![:\d])-?\d+\.\d+(?![:\d])")


def _aqua() -> dict:
    cards = json.loads((ROOT / "config" / "characters.json").read_text(encoding="utf-8"))
    return cards[0]


def test_resolve_actor_identity_uses_tier_and_omits_affinity() -> None:
    card = _aqua()
    fam = resolve_actor_identity("bilibili", "7001", character=card, relationship_view={"tier": "FAMILIAR"})
    assert fam["is_familiar"] is True
    assert fam["tier"] == "familiar_viewer"
    assert "affinity" not in fam

    close = resolve_actor_identity("bilibili", "7002", character=card, relationship_view={"tier": "CLOSE"})
    assert close["is_familiar"] is True
    assert close["tier"] == "familiar_viewer"
    assert "affinity" not in close

    acq = resolve_actor_identity("bilibili", "7003", character=card, relationship_view={"tier": "ACQUAINTANCE"})
    assert acq["is_familiar"] is False
    assert acq["tier"] == "stranger"
    assert "affinity" not in acq

    legacy = resolve_actor_identity("bilibili", "7004", character=card, relationship_view={"affinity": 65})
    assert legacy["is_familiar"] is True
    assert "affinity" not in legacy


def test_context_tree_base_excludes_volatile_fields_and_strips_old_directives() -> None:
    card = _aqua()
    base = build_base_node(
        card,
        channel="owner_chat",
        memories=["喜欢热乌龙茶"],
        memory_scope="owner",
        memories_in_user=True,
        speaker={"name": "动态测试者", "uid": "998877"},
        actor_identity={"tier": "bound_owner", "owner_address": "老板"},
        operating_account={"state": "logged_in", "name": "主号999"},
        activity_state="刚刚看了视频",
        scene_mode="daily",
    )
    base_dumped = json.dumps(list(base.messages), ensure_ascii=False)
    for dynamic_val in ("动态测试者", "998877", "主号999", "刚刚看了视频", "scene_mode", "daily"):
        assert dynamic_val not in base_dumped

    tree = create_context_tree(base)
    branch = fork_owner_chat_branch(
        tree,
        history=[
            {"role": "user", "content": "<runtime_directive>\n旧时间=08:00\n</runtime_directive>"},
            {"role": "user", "content": "早呀\n<runtime_directive>\n内联旧指令\n</runtime_directive>"},
            {"role": "assistant", "content": "早安！"},
        ],
        current_message="现在几点啦？",
        local_clock="22:15",
        tier="CLOSE",
    )
    msgs = render_openai_messages(tree, branch.node_id)
    joined = json.dumps(msgs, ensure_ascii=False)
    assert "旧时间=08:00" not in joined
    assert "内联旧指令" not in joined
    assert msgs[-2]["role"] == "user" and "<runtime_directive>" in msgs[-2]["content"]
    assert "22:15" in msgs[-2]["content"]
    assert "亲近" in msgs[-2]["content"]
    assert not _FLOAT_RE.search(msgs[-2]["content"])
    assert msgs[-1] == {"role": "user", "content": "现在几点啦？"}

    # Appending another reply + user turn strips the previous turn's <runtime_directive> on render.
    append_branch_turn(tree, branch.node_id, {"role": "assistant", "content": "十点一刻啦。"})
    append_branch_turn(tree, branch.node_id, {"role": "user", "content": "<runtime_directive>\n最新时间=22:16\n</runtime_directive>"})
    append_branch_turn(tree, branch.node_id, {"role": "user", "content": "那去休息吧"})
    msgs_turn2 = render_openai_messages(tree, branch.node_id)
    dir_count = sum(1 for m in msgs_turn2 if "<runtime_directive>" in str(m.get("content") or ""))
    assert dir_count == 1
    assert "22:15" not in json.dumps(msgs_turn2, ensure_ascii=False)
    assert "22:16" in msgs_turn2[-2]["content"]

    # Check floor, top_level, and DM forks omit raw affinity and place <runtime_directive> at tail.
    top = fork_top_level_comment_branch(tree, extra_context={"relationship": {"affinity": 80, "tier": "FAMILIAR", "stage": "熟悉"}})
    floor = fork_comment_floor_branch(
        tree,
        root_id="r1",
        timeline=[{"comment_id": "c1", "author_uid": "u1", "author_name": "路人", "text": "好稳"}],
        extra_context={"relationship": {"affinity": 80, "tier": "FAMILIAR", "stage": "熟悉"}},
    )
    dm = fork_dm_session_branch(
        tree,
        peer_uid="u2",
        peer_name="朋友",
        open_messages=[{"message_id": "m1", "text": "在吗"}],
        peer_identity={"tier": "familiar_viewer", "affinity": 75},
    )
    for node in (top, floor, dm):
        rendered = render_openai_messages(tree, node.node_id)
        dumped = json.dumps(rendered, ensure_ascii=False)
        assert '"affinity"' not in dumped
        assert "<runtime_directive>" in rendered[-2]["content"]


def test_front_dialogue_ladder_and_task_model_context_neutral(settings) -> None:
    card = _aqua()
    msgs = front_dialogue._thin_system_messages(
        card,
        "req-ladder",
        "今晚干嘛",
        unified_memories=[{"content": "喜欢喝热茶"}],
        visual_anchor_blocks=[{"type": "text", "text": "[自身形象锚点]"}],
        history=[
            {"role": "user", "content": "hi\n<runtime_directive>\n旧\n</runtime_directive>"},
            {"role": "assistant", "content": "你好"},
        ],
        scene_mode="gaming",
        tier="CLOSE",
        local_clock="21:30",
        activity_state="刚开播",
    )
    assert msgs[0]["role"] == "system"
    assert "开黑" in msgs[0]["content"]
    assert "21:30" not in msgs[0]["content"]
    assert msgs[1]["content"] == [{"type": "text", "text": "[自身形象锚点]"}]
    assert "喜欢喝热茶" in msgs[2]["content"]
    assert msgs[3]["content"] == "hi"
    assert msgs[4]["content"] == "你好"
    assert msgs[-1]["role"] == "system" and "<runtime_directive>" in msgs[-1]["content"]
    assert "21:30" in msgs[-1]["content"] and "刚开播" in msgs[-1]["content"]

    prefix = l2_bridge.build_owner_system_prefix(card, "req-p", "hi", scene_mode="daily")
    assert "闲聊" in prefix[0]["content"]

    app = create_app(settings)
    try:
        neutral_ctx = app.state.runtime.tasks.model_context()
        assert "bilibili_owner" in neutral_ctx
        assert "当前角色卡" not in neutral_ctx
        assert "硬边界：" not in neutral_ctx
    finally:
        app.state.store.close()


async def test_transport_schedules_neutral_observer_for_non_temporary_owner_chat(settings, monkeypatch) -> None:
    app = create_app(settings)
    runtime = app.state.runtime
    observed_calls: list[dict] = []

    class _ObsProvider:
        async def generate_json(self, messages, schema, *, max_tokens):
            observed_calls.append({"messages": messages, "schema": schema, "max_tokens": max_tokens})
            return {
                "events": [
                    {
                        "event_type": "WARM_ACKNOWLEDGEMENT",
                        "confidence": 0.92,
                        "evidence": "Owner thanked partner warmly.",
                    }
                ],
                "candidate_beliefs": [
                    {
                        "subject": "owner",
                        "claim": "喜欢深夜听歌",
                        "confidence": 0.95,
                        "explicit_user_stated": True,
                    }
                ],
            }

    observer = NeutralObserverService(provider=_ObsProvider(), settings=ObserverSettings(enabled=True))
    affect = AffectRingBuffer()
    runtime.store.replace_character(runtime.character | {"bilibili_owner": {"uid": "101", "name": "老板"}})
    runtime.persona_runtime = SimpleNamespace(
        compiler=PersonaPromptCompiler(),
        affect=affect,
        observer=observer,
    )

    async def fake_model(messages, schema, **kwargs):
        if schema.get("title") == "TurnRoute":
            return {"route": "chat", "action": "chat"}
        return {"reply_markdown": "收到，随时陪你听歌！"}

    monkeypatch.setattr(runtime.llm, "generate_assistant_json", fake_model, raising=False)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            # Temporary chat must NOT schedule observer.
            await client.post(
                "/api/v1/agent/chat",
                json={"request_id": str(uuid4()), "message": "临时问一句", "temporary": True},
            )
            await asyncio.sleep(0.05)
            assert len(observed_calls) == 0

            # Non-temporary chat schedules observer and writes back belief & affect.
            req_id = str(uuid4())
            resp = await client.post(
                "/api/v1/agent/chat",
                json={"request_id": req_id, "message": "谢谢你啦，我超喜欢深夜听歌"},
            )
            assert resp.status_code == 200
            for task in list(observer._pending_tasks):
                await task
        assert len(observed_calls) == 1
        owner_uid = runtime.character["bilibili_owner"]["uid"]
        rel_dir = runtime.relationships.prompt_directive_view(runtime.character["id"], "bilibili", owner_uid)
        assert not rel_dir["verified_beliefs"]
        owner = runtime.relationships.owner_view(runtime.character, "", runtime.daily_memory)
        assert any(b.claim == "喜欢深夜听歌" for b in owner.verified_beliefs)
    finally:
        await app.state.bilibili_account.adapter.close()
        app.state.store.close()
