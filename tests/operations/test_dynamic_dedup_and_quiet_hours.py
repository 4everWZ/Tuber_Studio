"""Tests for dynamics 3-layer source dedup, quiet window, prompt summary injection, and closeout reservation."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tuber_studio.core.observations import ObservationItem
from tuber_studio.operations.channels.dynamics import Dynamics
from tuber_studio.operations.channels.dynamics.dedup import (
    apply_auto_source_dedup_guard,
    filter_auto_dynamic_sources,
    next_dynamic_active_timestamp,
    recent_consumed_source_ids,
)
from tuber_studio.operations.channels.dynamics.turns import evaluate_native_dynamic
from tuber_studio.operations.kernel.l2_bridge import render_openai_messages
from tuber_studio.persona.memory.observations import ObservationLedger


class _FakeAdapter:
    def __init__(self):
        self.published = []

    async def publish_dynamic(self, text, **kwargs):
        self.published.append(text)
        return {"dynamic_id": str(900000 + len(self.published)), "code": 0}

    async def refresh_account_status(self):
        return {"uid": "900", "name": "TestAccount"}


def _make_dynamics(settings, store, *, account_id: str = "900") -> Dynamics:
    adapter = _FakeAdapter()
    account = SimpleNamespace(
        adapter=adapter,
        credential_lock=asyncio.Lock(),
        credentials={"sessdata": "fixture", "csrf": "fixture"},
        credentials_configured=True,
        display_account_id=lambda: account_id,
        account_id=asyncio.coroutine(lambda: account_id)
        if hasattr(asyncio, "coroutine")
        else None,
    )

    async def _acc_id():
        return account_id

    account.account_id = _acc_id
    comments = SimpleNamespace(account=account)
    runtime = SimpleNamespace(operation_llm=SimpleNamespace(), generation_lock=asyncio.Lock())
    runtime.offline_generation = lambda _lane: runtime.generation_lock
    service = Dynamics(settings, store, runtime, comments, account=account)
    service.operations.configure({"enabled": True}, account_id=account_id, character=store.character())
    return service


def _seed_observations(store, *, character_id: str, account_id: str = "900") -> None:
    ledger = ObservationLedger(store)
    ledger.record_many([
        ObservationItem(
            id="obs_sys_evo_1",
            source_plugin_id="system_evolution",
            kind="system_evolution",
            scope="public",
            fictional=False,
            title="解锁了新的工坊能力",
            plain_fact="工坊开启了新的工坊能力。",
            evidence={"change_key": "cap:1"},
            self_relevance=0.9,
            novelty=0.9,
            surface_policy="proactive_eligible",
            dedup_key="sys_evo:cap:1",
            occurred_at=time.time() - 60,
            observed_at=time.time() - 60,
            character_id=character_id,
            account_id=account_id,
            tags=["system_evolution"],
        ),
        ObservationItem(
            id="obs_followup_1",
            source_plugin_id="bilibili_sightings",
            kind="own_post_followup",
            scope="public",
            fictional=False,
            title="评论区互动",
            plain_fact="观众夸了最新视频的节奏很轻快。",
            evidence={
                "comment_id": "778899",
                "dynamic_id": "556677",
                "root_id": "556677",
                "author_uid": "12345",
                "author_name": "小鱼粉",
                "verbatim_excerpt": "节奏好轻快！",
                "source_url": "https://t.bilibili.com/556677#reply778899",
            },
            self_relevance=0.9,
            novelty=0.9,
            surface_policy="proactive_eligible",
            dedup_key="followup:556677:778899",
            occurred_at=time.time() - 30,
            observed_at=time.time() - 30,
            character_id=character_id,
            account_id=account_id,
            tags=["own_post_followup"],
        ),
    ])


def test_source_dedup_excludes_system_evolution_and_recently_posted_sources(settings, store):
    service = _make_dynamics(settings, store)
    char = store.character()
    _seed_observations(store, character_id=char["id"])

    all_sources = service._sources()
    ids = {s["id"] for s in all_sources}
    assert "obs:obs_sys_evo_1" in ids
    assert "obs:obs_followup_1" in ids

    # Without consumed history, system_evolution is filtered out of auto pool, followup remains.
    auto_filtered = filter_auto_dynamic_sources(all_sources, consumed_ids=set())
    assert [s["id"] for s in auto_filtered if s["id"].startswith("obs:")] == ["obs:obs_followup_1"]

    # Explicit bound_ids still preserve system_evolution when auditing an existing draft.
    bound_filtered = filter_auto_dynamic_sources(
        all_sources, consumed_ids=set(), bound_ids=("obs:obs_sys_evo_1",)
    )
    assert any(s["id"] == "obs:obs_sys_evo_1" for s in bound_filtered)

    # Record a published dynamic citing obs:obs_followup_1 (even with paraphrased text).
    now = time.time()
    store.execute(
        "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,"
        "source_ids,sources,status,receipt,created_at,updated_at,published_at,attempted_at,content_hash,manual,account_id) "
        "VALUES(1,?,?,'m','已经聊过啦','r',?,?,'published',?,?,?,?,?,?,0,'900')",
        (
            char["id"],
            char["version"],
            json.dumps(["obs:obs_followup_1"]),
            json.dumps([{"id": "obs:obs_followup_1"}]),
            json.dumps({"dynamic_id": "888888"}),
            now - 3600,
            now - 3600,
            now - 3600,
            now - 3600,
            "hash1",
        ),
    )

    consumed = recent_consumed_source_ids(store, account_id="900", character_id=char["id"])
    assert "obs:obs_followup_1" in consumed
    assert not [s for s in filter_auto_dynamic_sources(all_sources, consumed_ids=consumed) if s["id"].startswith("obs:")]

    # Post-generation guard converts reworded repeat post into wait.
    guarded = apply_auto_source_dedup_guard(
        {"action": "post", "content": "换种说法再发一遍", "source_ids": ["obs:obs_followup_1"]},
        consumed,
    )
    assert guarded["action"] == "wait"
    assert guarded["content"] == ""


def test_quiet_hours_helper_and_evaluator_deferral(settings, store, monkeypatch):
    tz = ZoneInfo("Asia/Shanghai")
    night_ts = datetime(2026, 12, 17, 2, 30, tzinfo=tz).timestamp()
    day_ts = datetime(2026, 12, 17, 14, 15, tzinfo=tz).timestamp()
    assert next_dynamic_active_timestamp(day_ts, "Asia/Shanghai") is None
    nxt = next_dynamic_active_timestamp(night_ts, "Asia/Shanghai")
    assert nxt == datetime(2026, 12, 17, 9, 0, tzinfo=tz).timestamp()

    late_ts = datetime(2026, 12, 17, 23, 45, tzinfo=tz).timestamp()
    assert next_dynamic_active_timestamp(late_ts, "Asia/Shanghai") == datetime(2026, 12, 18, 9, 0, tzinfo=tz).timestamp()

    service = _make_dynamics(settings, store)
    asyncio.run(service.set_policy({"enabled": True, "quiet_window_enabled": True}))
    monkeypatch.setattr(time, "time", lambda: night_ts)
    decision = asyncio.run(service.evaluate(manual=False))
    assert decision["action"] == "wait"
    assert "夜间静默" in decision["reason"]


def test_closeout_neither_reserves_a_slot_nor_bypasses_min_interval(settings, store):
    service = _make_dynamics(settings, store)
    char = store.character()
    asyncio.run(
        service.set_policy({
            "enabled": True,
            "auto_publish": True,
            "max_posts_per_day": 4,
            "min_post_interval_seconds": 10800,
        })
    )
    now = time.time()
    # Enabled closeout schedule in DB.
    store.execute(
        "CREATE TABLE IF NOT EXISTS operation_schedules("
        "id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, closeout TEXT)"
    )
    store.execute(
        "INSERT INTO operation_schedules(id, kind, enabled, closeout) VALUES('s1', 'daily_window', 1, ?)",
        (json.dumps({"dynamic_mode": "automatic"}),),
    )

    # 3 daytime dynamics already attempted within last 30 minutes.
    for idx in range(3):
        store.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,content,status,attempted_at,created_at,updated_at,account_id) "
            "VALUES(?,?,?,'published',?,?,?,'900')",
            (char["id"], char["version"], f"post-{idx}", now - 1800 + idx * 60, now - 1800, now - 1800),
        )

    with pytest.raises(ValueError, match="间隔"):
        service._quota(autonomous=True)
    asyncio.run(service.set_policy({"min_post_interval_seconds": 0}))
    service._quota(autonomous=True)


def test_recent_dynamic_provenance_without_caption_in_native_prompt(settings, store, monkeypatch):
    service = _make_dynamics(settings, store)
    char = store.character()
    now = time.time()
    store.execute(
        "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,"
        "source_ids,sources,status,receipt,created_at,updated_at,published_at,attempted_at,content_hash,manual,account_id) "
        "VALUES(1,?,?,'m','刚看完一个手工视频太好玩了！','r',?,?,'published',?,?,?,?,?,?,0,'900')",
        (
            char["id"],
            char["version"],
            json.dumps(["video:BV1xx411c7mD"]),
            json.dumps([{"id": "video:BV1xx411c7mD"}]),
            json.dumps({"dynamic_id": "777777"}),
            now - 1200,
            now - 1200,
            now - 1200,
            now - 1200,
            "hash2",
        ),
    )

    recent = service._recent_public_posts(char)
    assert len(recent) == 1
    assert set(recent[0]) == {"published_at", "source_ids"}
    assert recent[0]["source_ids"] == ["video:BV1xx411c7mD"]

    captured = {}

    async def fake_run_tool_session(_runtime, tree, node_id, _tool_session, **_kwargs):
        rendered = render_openai_messages(tree, node_id)
        captured["prompt_text"] = "\n".join(str(m.get("content") or "") for m in rendered)
        return SimpleNamespace(
            action="skip",
            text="",
            skip_reason="no_interest",
            skip_explanation="test",
            tool_calls=[{"name": "skip_reply", "arguments": {"reason": "no_interest"}}],
            terminal_arguments=None,
            terminal_issue=None,
        )

    from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn

    async def fake_editorial_create(*_args, **_kwargs):
        return ResponseTurn(
            "ed-draft",
            (
                FunctionCall(
                    "ed-1",
                    "decide_dynamic_editorial",
                    {
                        "decision": "draft",
                        "reason": "测试起草阶段提示词",
                        "source_ids": [],
                        "angle": "分享当下观察",
                        "opening_approach": "",
                        "next_evaluation_seconds": 1800,
                    },
                ),
            ),
            "",
            {},
        )

    service.runtime.operation_responses = SimpleNamespace(create=fake_editorial_create)
    monkeypatch.setattr("tuber_studio.operations.channels.dynamics.turns.run_tool_session", fake_run_tool_session)
    asyncio.run(
        evaluate_native_dynamic(
            service,
            char=char,
            evaluation_account="900",
            recent_posts=recent,
            related_posts=[],
            public_sources=[],
            unified_public=[],
            current_time=datetime.now().astimezone().isoformat(),
        )
    )
    assert "近期已发布动态" in captured["prompt_text"]
    assert "刚看完一个手工视频" not in captured["prompt_text"]
    assert "video:BV1xx411c7mD" in captured["prompt_text"]
