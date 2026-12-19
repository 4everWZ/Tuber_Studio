"""Tests for Dual-Brain Duplex runtime, CognitiveBrief, VoiceBridge, routes, and Heartbeat wiring."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.core.models import Event
from tuber_studio.infra.inference.realtime_voice import build_ticket_context, sign_voice_fields
from tuber_studio.live.session.cognitive_brain import CognitiveBrief, LiveCognitiveBrain
from tuber_studio.live.session.duplex_arbiter import P0_INTERRUPT, P1_HIGH, P2_NORMAL, P3_PROACTIVE
from tuber_studio.persona.control_specs import PersonaControlProvider
from tuber_studio.persona.memory.fts_index import record_game_milestone
from tuber_studio.persona.memory.recall import recall_history


class _Overlay:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.messages.append(message)


async def _wait_for(predicate, *, timeout: float = 3.0):
    async with asyncio.timeout(timeout):
        while not (result := predicate()):
            await asyncio.sleep(0.01)
        return result


def test_cognitive_brief_strict_validation_and_plan_limit():
    with pytest.raises(ValidationError):
        CognitiveBrief(plan_steps=[f"step-{i}" for i in range(7)])

    with pytest.raises(ValidationError):
        CognitiveBrief(unknown_field="x")  # type: ignore[call-arg]

    brief = CognitiveBrief(
        revision=2,
        updated_at=1000.0,
        active_goal="  探索矿洞第10层  ",
        plan_steps=["准备十字镐", "带够食物", ""],
        running_narrative="刚从海边回来准备下矿",
        callback_jokes=["防风草大丰收"],
        emotional_stance="cheerful",
        speaking_hints=["节奏轻快"],
        game_directives=["move_down"],
    )
    assert brief.active_goal == "探索矿洞第10层"
    assert brief.plan_steps == ["准备十字镐", "带够食物"]
    assert not brief.is_empty()


async def test_cognitive_brain_persistence_131k_compaction_and_silent_degradation(settings, store):
    char = store.character()
    compacted_calls: list[int] = []

    class _BrainProvider:
        def __init__(self) -> None:
            self.config = {
                **settings.data["omni"],
                "context_source": "declared",
                "context_tokens": 512,
                "native_context_tokens": 131072,
                "auto_compact_token_limit": 400,
                "compaction_max_tokens": 64,
                "compaction_max_retries": 0,
                "max_tokens": 96,
            }
            self.server_tokens = 512
            self.profile_error = None
            self.uses_model_card = False
            self.summarize_count = 0
            self.fail_next_json = False

        async def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            has_summary = any("前文对话摘要" in str(m.get("content") or "") or m.get("kind") == "summary" for m in messages)
            if has_summary or any("摘要" in str(m.get("content") or "") and m.get("role") == "user" for m in messages):
                return 120
            # Trigger 90% compaction threshold once enough history items accumulate.
            total_chars = sum(len(str(m.get("content") or "")) for m in messages)
            return 490 if total_chars > 900 else 180

        async def summarize(self, messages: list[dict[str, Any]], *, max_tokens: int | None = None) -> str:
            self.summarize_count += 1
            compacted_calls.append(len(messages))
            return "本场慢脑压缩摘要：主播正在带观众逛像素农场并聊到了防风草梗。"

        async def generate_json(self, messages: list[dict[str, Any]], schema: dict[str, Any], *, max_tokens: int) -> dict[str, Any]:
            assert "$defs" not in json.dumps(schema)
            if self.fail_next_json:
                raise TimeoutError("slow brain simulated timeout")
            return {
                "active_goal": "整理春季农田与浇水",
                "plan_steps": ["先去洒水", "顺便回答弹幕"],
                "running_narrative": "刚刚买好防风草种子准备播种",
                "callback_jokes": ["防风草大王"],
                "emotional_stance": "excited",
                "speaking_hints": ["语速保持自然"],
                "game_directives": ["water_crops"],
            }

    provider = _BrainProvider()
    brain = LiveCognitiveBrain(settings, store, provider, timeout_seconds=2.0)
    brain.bind_scope("game:stardew-1", char, session_id="sess-1")
    assert brain.scope == "live_brain:public:v2:game:stardew-1"

    for i in range(6):
        brain.record_spoken_receipt(
            event_id=f"ev-{i}",
            speaker=f"观众{i}",
            user_text="今晚种什么作物比较好？" * 5,
            spoken_text="我准备先种防风草再看看水壶！" * 5,
            character=char,
        )

    updated = await brain.maybe_refresh(force=True, reason="spoken_receipt", character=char)
    assert updated.revision == 1
    assert updated.active_goal == "整理春季农田与浇水"
    assert updated.callback_jokes == ["防风草大王"]
    assert provider.summarize_count >= 1
    assert compacted_calls

    status = brain.status()
    assert status["scope"] == "live_brain:public:v2:game:stardew-1"
    assert status["compact_count"] >= 1
    assert status["occupancy_percent"] is not None
    assert status["brief"]["revision"] == 1

    # Silent degradation on timeout/failure keeps previous validated CognitiveBrief intact.
    provider.fail_next_json = True
    brain.record_spoken_receipt(
        event_id="ev-fail",
        speaker="观众X",
        user_text="再聊聊",
        spoken_text="好呀",
        character=char,
    )
    degraded = await brain.maybe_refresh(force=True, reason="spoken_receipt", character=char)
    assert degraded.revision == 1
    assert degraded.active_goal == "整理春季农田与浇水"
    assert brain.status()["refresh_failures"] == 1

    # Simulate process restart: new LiveCognitiveBrain instance resumes SQLite state cleanly.
    resumed = LiveCognitiveBrain(settings, store, provider)
    resumed_brief = resumed.bind_scope("game:stardew-1", char, session_id="sess-1")
    assert resumed_brief.revision == 1
    assert resumed_brief.active_goal == "整理春季农田与浇水"
    assert resumed.status()["compact_count"] >= 1
    # Must never write to live:<session_id> in context_windows.
    assert store.all("SELECT * FROM context_windows WHERE mode LIKE 'live:%'") == []


async def test_duplex_arbiter_p0_preemption_single_shot_interrupted_spoken_and_game_hooks(
    runtime, store, monkeypatch
):
    captured_frames: list[list[dict[str, Any]]] = []
    captured_thinking: list[bool | None] = []
    game_hook_payloads: list[dict[str, Any]] = []

    class _FastAndSlowStub:
        config = {**runtime.settings.data["omni"], "max_tokens": 160}
        server_tokens = 131072
        profile_error = None
        uses_model_card = False

        async def close(self) -> None:
            return None

        async def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            return sum(len(str(m.get("content") or "")) for m in messages) // 2 + 16

        async def generate_live_json(
            self,
            messages: list[dict[str, Any]],
            schema: dict[str, Any],
            *,
            max_tokens: int,
            enable_thinking: bool | None = None,
        ) -> dict[str, Any]:
            captured_frames.append(messages)
            captured_thinking.append(self.config.get("enable_thinking") if enable_thinking is None else enable_thinking)
            user_msg = next(m for m in messages if m["content"].startswith("当前观众消息："))
            ev = json.loads(user_msg["content"].split("：", 1)[1])
            if ev.get("platform") == "voice_bridge":
                return {"spoken_text": "收到指挥！我立刻切过去看看情况。", "reply_to": [ev["event_id"]]}
            if ev.get("platform") == "game_delta":
                return {"spoken_text": "哇，前面突然刷出宝箱了！", "reply_to": [ev["event_id"]]}
            return {"spoken_text": "今天天气真好，我们慢慢逛逛小镇广场吧。", "reply_to": [ev["event_id"]]}

        async def generate_json(
            self,
            messages: list[dict[str, Any]],
            schema: dict[str, Any],
            *,
            max_tokens: int,
            enable_thinking: bool | None = None,
        ) -> dict[str, Any]:
            if any("CognitiveBrief" in str(m.get("content") or "") for m in messages):
                return {
                    "active_goal": "配合号主探索广场",
                    "plan_steps": ["回应观众", "执行游戏指令"],
                    "running_narrative": "正在小镇广场散步",
                    "callback_jokes": ["广场迷路王"],
                    "emotional_stance": "cheerful",
                    "speaking_hints": ["自然简短"],
                    "game_directives": ["inspect_plaza"],
                }
            return await self.generate_live_json(
                messages, schema, max_tokens=max_tokens, enable_thinking=enable_thinking
            )

    stub = _FastAndSlowStub()
    runtime.replace_providers(llm=stub, chat_llm=stub, operation_llm=stub)
    runtime.live.set_game_executor_hook = runtime.live.arbiter.set_game_executor_hook
    runtime.live.arbiter.set_game_executor_hook(lambda payload: game_hook_payloads.append(payload))
    runtime.live.arbiter.proactive_cooldown_seconds = 0.05

    await runtime.control("start")
    overlay = _Overlay()
    owner = await runtime.live.attach_overlay(overlay)

    # Verify all 4 duplex loops are active and priority classification works.
    arb_status = runtime.live.arbiter.status()
    assert arb_status["running"] is True
    assert all(arb_status["loops"].values())
    assert runtime.live.arbiter.classify_priority({"type": "owner_voice"}) == P0_INTERRUPT
    assert runtime.live.arbiter.classify_priority({"type": "chat", "metadata": {"_is_owner": True}}) == P1_HIGH
    assert runtime.live.arbiter.classify_priority({"type": "chat"}) == P2_NORMAL
    assert runtime.live.arbiter.classify_priority({"type": "proactive"}) == P3_PROACTIVE

    # Start utterance #1 and simulate mid-play progress ACK before P0_INTERRUPT.
    res1 = await runtime.live.submit(
        Event(event_id="norm-1", platform="bilibili", platform_user_id="501", display_name="路人甲", text="广场风景怎么样")
    )
    play1 = await _wait_for(
        lambda: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] == res1["job_id"]), None)
    )
    assert play1["generation"] >= 1
    assert captured_thinking[0] is True

    ack1 = {"job_id": play1["job_id"], "playback_token": play1["playback_token"]}
    assert await runtime.live.acknowledge(owner, ack1 | {"type": "started"})
    assert await runtime.live.acknowledge(
        owner,
        ack1 | {"type": "progress", "position": 0.4, "mouth": 0.6, "paused": False, "played_text": "今天天气真好，"},
    )

    # Trigger P0_INTERRUPT: immediately preempts job 1, sends {"type": "preempt", ...}, captures interrupted_spoken.
    interrupt_res = await runtime.live.arbiter.trigger_p0_interrupt(
        reason="号主实时插话",
        text="快看右边路口！",
        speaker_name="号主",
        event_id="p0-voice-1",
    )
    assert interrupt_res["preempted"] is True
    assert interrupt_res["preempted_job_id"] == res1["job_id"]
    preempt_msg = await _wait_for(
        lambda: next((m for m in overlay.messages if m["type"] == "preempt" and m["job_id"] == res1["job_id"]), None)
    )
    assert preempt_msg["generation"] == interrupt_res["generation"]
    assert store.job(res1["job_id"])["status"] == "cancelled"

    # Utterance #2 plays immediately, receives single-shot interrupted_spoken in snapshot, then clears it.
    play2 = await _wait_for(
        lambda: next(
            (m for m in overlay.messages if m["type"] == "play" and m["job_id"] == interrupt_res["job_id"]),
            None,
        )
    )
    assert play2["generation"] > play1["generation"]
    assert runtime.live.interrupted_spoken is None  # Consumed cleanly after rendering!

    frame2 = captured_frames[-1]
    snap_msg2 = next(m["content"] for m in frame2 if m["content"].startswith("直播间状态快照："))
    snap2 = json.loads(snap_msg2.split("：", 1)[1])
    assert snap2["interrupted_spoken"] == "今天天气真好，"

    async def ack_job(job_id: str) -> None:
        seen_tokens: set[str] = set()
        async with asyncio.timeout(3.0):
            while runtime.live.busy or runtime.live.current_id == job_id:
                for msg in list(overlay.messages):
                    if (
                        msg.get("type") == "play"
                        and msg.get("job_id") == job_id
                        and msg.get("playback_token") not in seen_tokens
                    ):
                        seen_tokens.add(msg["playback_token"])
                        ack = {"job_id": job_id, "playback_token": msg["playback_token"]}
                        await runtime.live.acknowledge(owner, ack | {"type": "started"})
                        await runtime.live.acknowledge(owner, ack | {"type": "ended"})
                if not runtime.live.busy:
                    break
                await asyncio.sleep(0.01)

    await ack_job(play2["job_id"])

    # Next normal turn (after short proactive delta) must NOT contain stale interrupted_spoken,
    # and Slow Brain's CognitiveBrief + GameExecutor hook must activate.
    await asyncio.sleep(0.08)
    runtime.live.arbiter.push_game_delta({"event": "chest_spawned"}, notable=True, summary="路边出现闪光宝箱")
    play3 = await _wait_for(
        lambda: next((m for m in overlay.messages if m["type"] == "play" and m["job_id"] not in {play1["job_id"], play2["job_id"]}), None)
    )
    frame3 = captured_frames[-1]
    snap_msg3 = next(m["content"] for m in frame3 if m["content"].startswith("直播间状态快照："))
    snap3 = json.loads(snap_msg3.split("：", 1)[1])
    assert "interrupted_spoken" not in snap3

    await ack_job(play3["job_id"])

    # Slow Cognitive Loop updates CognitiveBrief and dispatches game_directives to GameExecutor hook.
    await _wait_for(lambda: len(game_hook_payloads) >= 1)
    assert game_hook_payloads[0]["directives"] == ["inspect_plaza"]
    assert any(
        "【慢脑实时简报·CognitiveBrief】" in m["content"]
        for m in captured_frames[-1]
        if isinstance(m.get("content"), str)
    )
    assert not hasattr(runtime.live, "recent_spoken")


async def test_live_brain_rejects_stale_scope_and_keeps_receipts_during_generation(settings, store):
    entered = asyncio.Event()
    release = asyncio.Event()
    prompts = []

    class BlockingProvider:
        config = settings.data["omni"]

        async def count_tokens(self, messages):
            return 200

        async def generate_json(self, messages, schema, *, max_tokens):
            prompts.append(messages)
            entered.set()
            await release.wait()
            return {"active_goal": "当前节目目标"}

    char = store.character()
    brain = LiveCognitiveBrain(settings, store, BlockingProvider())
    brain.bind_scope("show-a", char)
    brain.record_spoken_receipt(
        event_id="played-a", speaker="观众", user_text="初次提问", spoken_text="第一条已播回执",
    )
    first = asyncio.create_task(brain.maybe_refresh(force=True))
    await asyncio.wait_for(entered.wait(), 1)
    brain.record_spoken_receipt(
        event_id="played-inflight", speaker="观众", user_text="接着问", spoken_text="模型在途时播完",
    )
    release.set()
    assert (await first).revision == 1
    window = brain.context_manager.existing(brain.scope, char)
    assert [item["source_event_id"] for item in json.loads(window["history"])] == [
        "played-a", "brief:r1", "played-inflight",
    ]
    assert brain.has_pending_observations

    entered.clear()
    release.clear()
    late = asyncio.create_task(brain.maybe_refresh(force=True))
    await asyncio.wait_for(entered.wait(), 1)
    assert "模型在途时播完" in json.dumps(prompts[-1], ensure_ascii=False)
    brain.bind_scope("show-b", char)
    release.set()
    assert (await late).revision == 0
    assert brain.brief.revision == 0
    assert store.one("SELECT revision FROM live_cognitive_briefs WHERE scope=?", ("live_brain:public:v2:show-b",)) is None
    assert brain.bind_scope("show-a", char).revision == 1
    assert brain.has_pending_observations


async def test_live_restart_recovers_public_session_and_replays_only_missing_receipts(runtime):
    from tuber_studio.live.session import LiveSession

    await runtime.live.control("start")
    previous = runtime.live
    char = runtime.character
    session_id = previous.session_id
    event = Event(type="chat", platform="bilibili", event_id="last-before-restart", text="仍需续接的公开问题")
    event_pk, _ = runtime.store.add_event(event, session_id, "completed")
    now = time.time()
    runtime.store.execute(
        "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
        "VALUES(?,?,?,?,?,'completed',?,?,?)",
        ("recover-this-job", event_pk, session_id, char["id"], char["version"], "进程中断前播报已完成", now, now),
    )
    runtime.store.execute(
        "INSERT INTO live_cognitive_briefs(scope,character_id,character_version,session_id,brief_json) VALUES(?,?,?,?,?)",
        ("live_brain:" + session_id, char["id"], char["version"], session_id,
         CognitiveBrief(running_narrative="旧版曾混入私有资料", revision=8).model_dump_json()),
    )

    restarted = LiveSession(runtime)
    await restarted.control("start")
    assert restarted.session_id == session_id
    assert restarted.cognitive_brain.brief.revision == 0
    history = restarted.cognitive_brain.context_manager.existing(restarted.cognitive_brain.scope, char)["history"]
    assert "进程中断前播报已完成" in history
    assert "旧版曾混入私有资料" not in history

    restarted_again = LiveSession(runtime)
    await restarted_again.control("start")
    history = restarted_again.cognitive_brain.context_manager.existing(restarted_again.cognitive_brain.scope, char)["history"]
    assert [m["source_event_id"] for m in json.loads(history)] == ["spoken:recover-this-job"]
    await restarted_again.control("stop")
    await restarted_again.control("start")
    assert restarted_again.session_id != session_id


async def test_legacy_voice_receipt_is_excluded_from_live_and_episodic_recall(runtime):
    live = runtime.live
    await live.control("start")
    char = runtime.character
    marker = "蓝桐籽导播备忘"
    query = "蓝桐籽"
    store = runtime.store
    old = Event(platform="bilibili", event_id="old-director-signed", text=marker)
    old_id, _ = store.add_event(old, live.session_id, "completed")
    now = time.time()
    store.execute(
        "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
        "VALUES(?,?,?,?,?,'completed',?,?,?)",
        ("old-private-job", old_id, live.session_id, char["id"], char["version"], "私下确认安排", now, now),
    )
    runtime.episodic_fts.index_entry(
        source_kind="live_spoken_episode", source_key="old-private-job", character_id=char["id"],
        scope="public", content=marker, occurred_at=now,
    )
    runtime.context.memory.record("live:" + live.session_id, char, old.event_id, "user", marker)
    # Simulate the index and grounded rows left by the pre-isolation release.
    private = old.model_copy(update={"platform": "voice_bridge"})
    store.execute("UPDATE events SET payload=? WHERE id=?", (private.model_dump_json(), old_id))
    runtime.unified_memory.add_memory(
        marker, character_id=char["id"], scope="public", source="dreaming", source_key="old-private-job",
    )
    assert runtime.unified_memory.for_prompt("public", character_id=char["id"]) == []

    with pytest.raises(ValueError, match="认证导播"):
        await live.submit(private.model_copy(update={"event_id": "untrusted-director-repost"}))
    with pytest.raises(ValueError, match="不可进入情景索引"):
        runtime.episodic_fts.index_entry(
            source_kind="live_spoken_episode", source_key="old-private-job", character_id=char["id"],
            scope="public", content=marker,
        )
    assert not live.recall_session_history(query)["turns"]
    grounded = runtime.context.memory.retrieve("live:" + live.session_id, char, query, event_id=old.event_id)
    assert grounded["evidence"] == []
    assert runtime.episodic_fts.search(query, scope="public", character_id=char["id"]) == []
    assert not recall_history(store, query=query, scope="public", character_id=char["id"])["items"]
    assert runtime.episodic_fts.rebuild_from_store()["live_spoken_episode"] == 0
    dream = await runtime.memory_dreaming.run_once(scope="public", character_id=char["id"], llm=runtime.operation_llm)
    assert dream["events_scanned"] == 0

    event = Event(platform="bilibili", event_id="old-public", text="请看梨木画框")
    event_pk, _ = store.add_event(event, live.session_id, "completed")
    sql = (
        "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
        "VALUES(?,?,?,?,?,'completed',?,?,?)"
    )
    store.execute(sql, ("public-original", event_pk, live.session_id, char["id"], char["version"], "已经看到了。", now, now))
    with store.db:
        for index in range(205):
            other_event = Event(platform="bilibili", event_id=f"later-{index}", text="今天有点热")
            other_pk = store.db.execute(
                "INSERT INTO events(event_key,event_id,session_id,payload,status,created_at) VALUES(?,?,?,?,'completed',?)",
                (other_event.event_id, other_event.event_id, live.session_id, other_event.model_dump_json(), now + index + 1),
            ).lastrowid
            store.db.execute(
                sql, (f"later-job-{index}", other_pk, live.session_id, char["id"], char["version"], "调低空调。", now + index + 1, now + index + 1),
            )
    assert [turn["event_id"] for turn in live.recall_session_history("梨木画框")["turns"]] == ["old-public"]


async def test_voice_bridge_origin_verification_owner_isolation_and_routes(settings, monkeypatch):
    gateway_key = "duplex-bridge-secret"
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    orig_provider_key = settings.provider_key
    monkeypatch.setattr(
        settings,
        "provider_key",
        lambda name: gateway_key if name == "omni" else orig_provider_key(name),
    )

    from tuber_studio.live.session import voice_bridge as vb_mod

    monkeypatch.setattr(vb_mod, "private_service", lambda cfg: ("https://studio.example", gateway_key))

    async def fake_mint(origin: str, token: str, *, path: str = "/v1/realtime") -> str:
        assert path == "/v1/realtime"
        return "bridge-ticket-1234567890"

    monkeypatch.setattr(vb_mod, "mint_ticket", fake_mint)

    # Seed an owner-private Always-On goal & check public live isolation.
    runtime.goals.create_goal(
        {
            "character_id": runtime.character["id"],
            "scope": "owner",
            "domain": "research",
            "title": "号主私人保密日程：准备生日惊喜",
            "trigger": "manual",
        }
    )

    headers = {"Authorization": "Bearer " + settings.admin_token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://studio.example") as client:
        # Start live session and start voice bridge via HTTP route.
        await client.post("/api/v1/live/start", headers=headers)
        started = (
            await client.post(
                "/api/v1/live/voice-bridge/start",
                headers=headers,
                json={"topic": "星露谷春耕联动"},
            )
        ).raise_for_status().json()
        assert started["active"] is True
        assert started["socket"].endswith("/v1/realtime?duplex=1")
        assert started["ticket"] == "bridge-ticket-1234567890"
        assert "world_state" in started["context_payload"]
        assert "cognitive_brief" in started["context_payload"]

        # Build valid omni.asr.v1 signed transcript vs forged transcript.
        char = runtime.character
        scope = (runtime.live.session_id, char["id"], int(char.get("version") or 1))
        ticket_ctx = build_ticket_context(gateway_key, "bridge-ticket-1234567890", scope)
        secret_directive = "晚饭以后悄悄整理蓝桐籽的备忘录。"
        fields = [ticket_ctx["ticket_hash"], "cap-1", 32000, secret_directive]
        valid_origin = {
            **ticket_ctx,
            "machine_text": secret_directive,
            "capture_id": "cap-1",
            "samples": 32000,
            "receipt": sign_voice_fields(gateway_key, ["omni.mic.v1", *fields]),
            "transcript_receipt": sign_voice_fields(gateway_key, ["omni.asr.v1", *fields]),
        }

        forged = await client.post(
            "/api/v1/live/voice-bridge/utterances",
            headers=headers,
            json={"origin": {**valid_origin, "transcript_receipt": "0" * 64}},
        )
        assert forged.status_code == 409

        accepted = (
            await client.post(
                "/api/v1/live/voice-bridge/utterances",
                headers=headers,
                json={"origin": valid_origin, "speaker_name": "号主"},
            )
        ).raise_for_status().json()
        assert accepted["accepted"] is True
        assert runtime.live.last_owner_seen_at is not None

        # Private directive text routed into Slow Brain must NEVER leak into public memory or public FTS/unified.
        assert runtime.unified_memory.for_prompt("public", character_id=char["id"]) == []
        assert accepted["job_id"] is None
        assert runtime.live.interrupt_count == 1
        assert runtime.store.all("SELECT * FROM events") == []
        assert runtime.store.all("SELECT * FROM grounded_memory") == []

        runtime.live.set_options(runtime.live.options().model_copy(update={"duplex_barge_in_enabled": False}))
        second_fields = [ticket_ctx["ticket_hash"], "cap-2", 32000, secret_directive]
        second = await client.post(
            "/api/v1/live/voice-bridge/utterances",
            headers=headers,
            json={"origin": {
                **valid_origin,
                "capture_id": "cap-2",
                "receipt": sign_voice_fields(gateway_key, ["omni.mic.v1", *second_fields]),
                "transcript_receipt": sign_voice_fields(gateway_key, ["omni.asr.v1", *second_fields]),
            }},
        )
        assert second.raise_for_status().json()["job_id"] is None
        assert runtime.live.interrupt_count == 1

        runtime.store.add_event(
            Event(platform="voice_bridge", event_id="legacy-director", text=secret_directive),
            runtime.live.session_id,
            "completed",
        )
        for endpoint in ("view", "studio"):
            live_view = await client.get(f"/api/v1/live/{endpoint}", headers=headers)
            assert secret_directive not in live_view.raise_for_status().text
        audit = await client.get("/api/v1/live/events", headers=headers)
        assert audit.raise_for_status().json()[0]["payload"]["text"] == secret_directive

        # Inspect /api/v1/live/brain endpoint.
        brain_resp = (await client.get("/api/v1/live/brain", headers=headers)).raise_for_status().json()
        assert brain_resp["voice_bridge"]["active"] is True
        assert brain_resp["voice_bridge"]["utterance_count"] == 2
        assert "brief" in brain_resp
        assert "cognitive_brain" in brain_resp
        assert "arbiter" in brain_resp

        # Stop voice bridge cleanly.
        stopped = (await client.post("/api/v1/live/voice-bridge/stop", headers=headers)).raise_for_status().json()
        assert stopped["active"] is False

        # Persona memory dreaming routes (GET & POST /run).
        record_game_milestone(
            runtime.store,
            source_key="gm:stardew:day1",
            game_id="stardew",
            character_id=char["id"],
            account_id="",
            title="星露谷",
            summary="春季第1天种下15颗防风草",
            occurred_at=time.time() - 5.0,
        )

        async def fake_dream_json(messages, schema, *, max_tokens):
            # Pick exact source_key from prompt episodes.
            user_content = json.loads(messages[-1]["content"])
            ep_key = user_content["verified_episodes"][0]["source_key"]
            return {
                "operations": [
                    {
                        "action": "add",
                        "target_memory_id": None,
                        "content": "主播在星露谷春季第1天种下了防风草。",
                        "tags": ["星露谷"],
                        "category": "milestone",
                        "source_key": ep_key,
                        "reason": "已核实游戏里程碑",
                    }
                ]
            }

        monkeypatch.setattr(runtime.operation_llm, "generate_json", fake_dream_json)
        dream_status = (await client.get("/api/v1/persona/memory-dreaming", headers=headers)).raise_for_status().json()
        assert dream_status["enabled"] is True
        dream_run = (
            await client.post(
                "/api/v1/persona/memory-dreaming/run",
                headers=headers,
                json={"scope": "public"},
            )
        ).raise_for_status().json()
        assert dream_run["status"] == "completed"
        assert dream_run["actions_applied"] == 1

        # Agent Always-On Goals routes (list, create, pause, resume, approve, step, cancel).
        goals_list = (await client.get("/api/v1/agent/goals", headers=headers)).raise_for_status().json()
        assert len(goals_list["goals"]) == 1

        # Ensure AlwaysOnActivityService public snapshot excludes owner goals.
        pub_act = runtime.activity_state.snapshot(char["id"], scope="public")
        assert pub_act["active_goals"] == []
        assert "准备生日惊喜" not in pub_act["summary"]

        created = (
            await client.post(
                "/api/v1/agent/goals",
                headers=headers,
                json={
                    "scope": "owner",
                    "domain": "general",
                    "title": "需要人工审批的外发目标",
                    "risk_tier": "T2",
                    "requires_approval": True,
                },
            )
        ).raise_for_status().json()["goal"]
        gid = created["id"]

        paused = (await client.post(f"/api/v1/agent/goals/{gid}/pause", headers=headers, json={"reason": "暂停检查"})).raise_for_status().json()["goal"]
        assert paused["status"] == "paused"

        resumed = (await client.post(f"/api/v1/agent/goals/{gid}/resume", headers=headers)).raise_for_status().json()["goal"]
        assert resumed["status"] == "active"

        stepped1 = (await client.post("/api/v1/agent/goals/step", headers=headers)).raise_for_status().json()["outcomes"]
        assert any(o["goal_id"] == gid and o["status"] == "waiting_approval" for o in stepped1)

        approved = (
            await client.post(
                f"/api/v1/agent/goals/{gid}/approve",
                headers=headers,
                json={"approved": True, "decision_note": "允许执行"},
            )
        ).raise_for_status().json()["goal"]
        assert approved["status"] == "active"

        stepped2 = (await client.post("/api/v1/agent/goals/step", headers=headers)).raise_for_status().json()["outcomes"]
        assert any(o["goal_id"] == gid and o["status"] == "blocked" for o in stepped2)
        task_id = runtime.goals.get_goal(gid).checkpoint.state["task_id"]
        from uuid import uuid4
        unrelated_id = str(uuid4())
        runtime.tasks.create(unrelated_id, "需要人工审批的外发目标", source_key="independent")
        saved = runtime.goals.get_goal(gid)
        outcomes = await runtime.goals.step_due_goals(now=saved.next_run_at + 1)
        assert any(o["goal_id"] == gid and o["status"] == "blocked" for o in outcomes)
        await client.post(f"/api/v1/agent/goals/{gid}/pause", headers=headers)
        assert runtime.tasks.executable(task_id)["status"] == "paused"
        assert runtime.tasks.executable(unrelated_id)["status"] == "queued"
        await client.post(f"/api/v1/agent/goals/{gid}/resume", headers=headers)
        assert runtime.tasks.executable(task_id)["status"] == "queued"
        await client.post(f"/api/v1/agent/goals/{gid}/cancel", headers=headers)
        assert runtime.tasks.executable(task_id)["status"] == "cancelled"

        g2 = (
            await client.post(
                "/api/v1/agent/goals",
                headers=headers,
                json={"scope": "owner", "domain": "general", "title": "待取消测试目标"},
            )
        ).raise_for_status().json()["goal"]
        cancelled = (
            await client.post(
                f"/api/v1/agent/goals/{g2['id']}/cancel",
                headers=headers,
                json={"reason": "测试取消"},
            )
        ).raise_for_status().json()["goal"]
        assert cancelled["status"] == "cancelled"


async def test_heartbeat_runs_dreaming_and_goals_respecting_toggles(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    char = runtime.character

    dream_calls: list[str] = []

    async def fake_dream_run_once(**kwargs):
        dream_calls.append(str(kwargs.get("scope")))
        return {"ok": True, "status": "noop", "scope": kwargs.get("scope")}

    monkeypatch.setattr(runtime.memory_dreaming, "run_once", fake_dream_run_once)

    due_goal = runtime.goals.create_goal(
        {
            "character_id": char["id"],
            "scope": "owner",
            "domain": "general",
            "title": "心跳驱动的低优先级目标",
            "next_run_at": 0.0,
        }
    )

    provider = PersonaControlProvider()
    # Disable both toggles first -> tick must NOT run dreaming or step goals.
    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="memory_dreaming_enabled", value=False),
        scope="persistent",
    )
    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="always_on_activity_enabled", value=False),
        scope="persistent",
    )
    await runtime.heartbeat.tick(snapshot={"account_id": "", "control_state": "off", "hot_topics": []})
    assert dream_calls == []
    assert runtime.goals.get_goal(due_goal.id).status == "active"

    # Re-enable both toggles -> tick executes low-priority dreaming & due goal stepping.
    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="memory_dreaming_enabled", value=True),
        scope="persistent",
    )
    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="always_on_activity_enabled", value=True),
        scope="persistent",
    )
    await runtime.heartbeat.tick(snapshot={"account_id": "", "control_state": "off", "hot_topics": []})
    assert set(dream_calls) == {"owner", "public"}
    assert runtime.goals.get_goal(due_goal.id).status == "active"
    assert runtime.goals.get_goal(due_goal.id).checkpoint.state.get("task_id")
