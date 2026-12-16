"""Unit tests for NeutralObserverService (zero-persona, allowlist, isolation, degraded health)."""

from __future__ import annotations

import asyncio

import pytest

from tuber_studio.core.plugins import PluginRegistry
from tuber_studio.persona.runtime import (
    INTERACTIVE_CHANNEL_ALLOWLIST,
    OBSERVER_JSON_SCHEMA,
    AffectRingBuffer,
    NeutralObserverService,
    ObserverSettings,
    RelationshipState,
    apply_semantic_event,
    load_fsm_rules,
    reconcile_beliefs,
)
from tuber_studio.persona.runtime.observer import OBSERVER_SYSTEM_PROMPT


class _FakeProvider:
    def __init__(self, response: dict | None = None, *, error: Exception | None = None, delay: float = 0.0) -> None:
        self.response = response or {"events": [], "candidate_beliefs": []}
        self.error = error
        self.delay = delay
        self.calls: list[tuple[list[dict], dict, int]] = []

    async def generate_json(self, messages: list[dict], schema: dict, *, max_tokens: int) -> dict:
        self.calls.append((messages, schema, max_tokens))
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response


def test_observer_prompt_and_schema_are_zero_persona() -> None:
    for persona_leak in ("Aqua", "大肥鱼", "本鲸", "白饭", "傲娇"):
        assert persona_leak not in OBSERVER_SYSTEM_PROMPT
    assert OBSERVER_JSON_SCHEMA["type"] == "object"
    assert OBSERVER_JSON_SCHEMA["additionalProperties"] is False
    assert set(OBSERVER_JSON_SCHEMA["required"]) == {"events", "candidate_beliefs"}


@pytest.mark.asyncio
async def test_observer_extracts_events_and_candidate_beliefs() -> None:
    provider = _FakeProvider(
        {
            "events": [
                {
                    "event_type": "USER_EXPRESSED_FATIGUE",
                    "confidence": 0.92,
                    "evidence": "User said they worked overtime and feel exhausted.",
                }
            ],
            "candidate_beliefs": [
                {
                    "subject": "owner",
                    "claim": "最近经常加班到深夜",
                    "confidence": 0.85,
                    "explicit_user_stated": True,
                }
            ],
        }
    )
    observer = NeutralObserverService(provider=provider)
    result = await observer.observe_turn(
        channel="owner_chat",
        user_text="今天加班到十点半，累坏了",
        assistant_text="辛苦啦，先喝口水歇会儿。",
        source_id="turn_42",
    )
    assert result is not None
    assert len(result.events) == 1
    assert result.events[0].event_type == "USER_EXPRESSED_FATIGUE"
    assert result.events[0].channel == "owner_chat"
    assert result.events[0].source_id == "turn_42"
    assert len(result.candidate_beliefs) == 1
    assert result.candidate_beliefs[0].source_id == "turn_42"
    assert observer.health().status == "ready"
    assert len(provider.calls) == 1
    assert provider.calls[0][0][0]["content"] == OBSERVER_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_observer_gating_by_enabled_and_channel_allowlist() -> None:
    provider = _FakeProvider()

    disabled = NeutralObserverService(provider=provider, settings=ObserverSettings(enabled=False))
    assert await disabled.observe_turn(channel="owner_chat", user_text="hi", assistant_text="hello") is None
    assert disabled.schedule_post_turn(channel="owner_chat", user_text="hi", assistant_text="hello") is None
    assert provider.calls == []

    enabled = NeutralObserverService(provider=provider, settings=ObserverSettings(enabled=True))
    for non_interactive in ("video_browsing", "video_comment", "dynamic"):
        assert (
            await enabled.observe_turn(channel=non_interactive, user_text="test", assistant_text="reply") is None
        )
        assert (
            enabled.schedule_post_turn(channel=non_interactive, user_text="test", assistant_text="reply") is None
        )
    assert provider.calls == []

    for allowed in sorted(INTERACTIVE_CHANNEL_ALLOWLIST):
        res = await enabled.observe_turn(channel=allowed, user_text="hello", assistant_text="world")
        assert res is not None
    assert len(provider.calls) == len(INTERACTIVE_CHANNEL_ALLOWLIST)


@pytest.mark.asyncio
async def test_observer_fault_isolation_marks_degraded_and_recovers() -> None:
    registry = PluginRegistry("observation")
    failing_provider = _FakeProvider(error=RuntimeError("upstream 502"))
    observer = NeutralObserverService(provider=failing_provider, registry=registry)

    result = await observer.observe_turn(
        channel="direct_message",
        user_text="hello",
        assistant_text="hi",
    )
    assert result is None
    health = observer.health()
    assert health.status == "degraded"
    assert health.last_error and "RuntimeError" in health.last_error

    # Timeout isolation also degrades without raising.
    slow_provider = _FakeProvider(delay=0.2)
    timed_observer = NeutralObserverService(provider=slow_provider, registry=registry, timeout_seconds=0.02)
    timed_result = await timed_observer.observe_turn(
        channel="live",
        user_text="hi",
        assistant_text="hey",
    )
    assert timed_result is None
    assert timed_observer.health().status == "degraded"
    assert "TimeoutError" in (timed_observer.health().last_error or "")

    # Subsequent healthy observation restores ready status.
    ok_provider = _FakeProvider({"events": [], "candidate_beliefs": []})
    ok_result = await timed_observer.observe_turn(
        channel="owner_chat",
        user_text="好一点了",
        assistant_text="那就好",
        provider=ok_provider,
    )
    assert ok_result is not None
    assert timed_observer.health().status == "ready"


@pytest.mark.asyncio
async def test_schedule_post_turn_integrates_reducer_and_affect_non_blocking() -> None:
    rules = load_fsm_rules()
    provider = _FakeProvider(
        {
            "events": [
                {"event_type": "WARM_ACKNOWLEDGEMENT", "confidence": 0.9, "evidence": "Thanked partner."}
            ],
            "candidate_beliefs": [
                {
                    "subject": "owner",
                    "claim": "偏好简洁直白回答",
                    "confidence": 0.95,
                    "explicit_user_stated": True,
                }
            ],
        }
    )
    observer = NeutralObserverService(provider=provider, rules=rules)
    state = RelationshipState(actor_key="owner", tier="ACQUAINTANCE", verified_sessions=5, updated_at=100.0)
    affect = AffectRingBuffer(rules=rules)

    def _apply(res) -> None:
        nonlocal state
        for ev in res.events:
            state = apply_semantic_event(state, ev, rules, now=200.0)
            affect.ingest_event("owner", ev, rules, now=200.0)
        state = reconcile_beliefs(state, res.candidate_beliefs, now=200.0, rules=rules)

    task = observer.schedule_post_turn(
        channel="owner_chat",
        user_text="谢谢你帮我整理得这么清楚！",
        assistant_text="小事一桩啦。",
        source_id="turn_99",
        on_result=_apply,
    )
    assert task is not None
    await task
    assert state.axes.trust > 0.0
    assert state.beliefs and state.beliefs[0].status == "verified"
    assert affect.project_directive("owner", now=200.0).avatar_emotion == "cheerful"
