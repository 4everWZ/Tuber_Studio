"""Unit tests for persona runtime FSM, hysteresis, epistemic hygiene, migration, and affect ring buffer."""

from __future__ import annotations

import math
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from tuber_studio.persona.runtime import (
    TIER_ORDER,
    AffectRingBuffer,
    CandidateBelief,
    RelationshipAxes,
    RelationshipState,
    SemanticEvent,
    apply_semantic_event,
    load_fsm_rules,
    migrate_legacy_affinity,
    normalize_scene_mode,
    reconcile_beliefs,
    record_verified_session,
)

_FLOAT_RE = re.compile(r"(?<![:\d])-?\d+\.\d+(?![:\d])")


def test_normalize_scene_mode_aliases_and_defaults() -> None:
    assert normalize_scene_mode("daily") == "chat"
    assert normalize_scene_mode("casual") == "chat"
    assert normalize_scene_mode("chat") == "chat"
    assert normalize_scene_mode("gaming") == "game"
    assert normalize_scene_mode("game") == "game"
    assert normalize_scene_mode("radio") == "radio"
    assert normalize_scene_mode("work") == "work"
    assert normalize_scene_mode(" GAMING ") == "game"
    assert normalize_scene_mode("unknown_mode") == "chat"
    assert normalize_scene_mode(None, default="work") == "work"


def test_relationship_axes_clamp_and_reject_non_finite() -> None:
    axes = RelationshipAxes(trust=2.5, familiarity=-3.0, friction=1.2)
    assert axes.trust == 1.0
    assert axes.familiarity == -1.0
    assert axes.friction == 1.0

    with pytest.raises(ValidationError):
        RelationshipAxes(trust=math.nan)
    with pytest.raises(ValidationError):
        RelationshipAxes(familiarity=math.inf)


def test_fsm_rules_contract_and_clean_strategy_hints() -> None:
    rules = load_fsm_rules()
    assert set(rules.tiers) == set(TIER_ORDER)
    assert [rules.tiers[t].label for t in TIER_ORDER] == ["宿敌", "戒备", "陌生", "认识", "熟悉", "亲近"]
    for tier_name, tier_rule in rules.tiers.items():
        assert not _FLOAT_RE.search(tier_rule.strategy_hint), f"{tier_name} strategy_hint leaked float"
    for event_name, ev_rule in rules.events.items():
        assert ev_rule.min_confidence >= 0.75, f"{event_name} min_confidence too low"


def test_apply_semantic_event_confidence_cooldown_step_limits_and_hysteresis() -> None:
    rules = load_fsm_rules()
    t0 = 1000.0
    state = RelationshipState(
        actor_key="viewer_1",
        tier="ACQUAINTANCE",
        axes=RelationshipAxes(trust=0.62, familiarity=0.5, friction=0.1),
        verified_sessions=4,
        updated_at=t0,
    )

    # Low confidence event is ignored without mutating input state.
    low_conf = SemanticEvent(event_type="MEANINGFUL_COLLABORATION", confidence=0.5)
    ignored = apply_semantic_event(state, low_conf, rules, now=t0 + 10)
    assert ignored.axes.trust == pytest.approx(0.62)
    assert ignored.tier == "ACQUAINTANCE"
    assert state.cooldowns == {}

    # High confidence boosts trust by clamped +0.05 -> 0.67, but verified_sessions=4 (<5) prevents promotion.
    collab = SemanticEvent(event_type="MEANINGFUL_COLLABORATION", confidence=0.9)
    after_collab = apply_semantic_event(state, collab, rules, now=t0 + 20)
    assert after_collab.axes.trust == pytest.approx(0.67)
    assert after_collab.axes.familiarity == pytest.approx(0.56)
    assert after_collab.axes.friction == pytest.approx(0.02)
    assert after_collab.tier == "ACQUAINTANCE"

    # Cooldown prevents immediate repeat of same event.
    during_cooldown = apply_semantic_event(after_collab, collab, rules, now=t0 + 100)
    assert during_cooldown.axes.trust == pytest.approx(0.67)

    # Reaching verified_sessions == 5 promotes ACQUAINTANCE -> FAMILIAR when trust >= 0.65.
    promoted = record_verified_session(after_collab, rules, now=t0 + 120, count=1)
    assert promoted.verified_sessions == 5
    assert promoted.tier == "FAMILIAR"

    # Hysteresis: dropping trust to 0.52 (below 0.65, above 0.40) stays FAMILIAR.
    attack = SemanticEvent(event_type="HOSTILE_ATTACK", confidence=0.95)
    after_one_attack = apply_semantic_event(promoted, attack, rules, now=t0 + 200)
    assert after_one_attack.axes.trust == pytest.approx(0.52)
    assert after_one_attack.axes.friction == pytest.approx(0.27)
    assert after_one_attack.tier == "FAMILIAR"

    # Second attack after cooldown (120s) drops trust to 0.37 <= 0.40 -> demotes to ACQUAINTANCE.
    after_two_attacks = apply_semantic_event(after_one_attack, attack, rules, now=t0 + 350)
    assert after_two_attacks.axes.trust == pytest.approx(0.37)
    assert after_two_attacks.tier == "ACQUAINTANCE"


def test_reconcile_beliefs_epistemic_hygiene() -> None:
    rules = load_fsm_rules()
    t0 = 2000.0
    state = RelationshipState(actor_key="owner", updated_at=t0)

    # Single inferred candidate remains candidate with TTL.
    s1 = reconcile_beliefs(
        state,
        [CandidateBelief(subject="owner", claim="喜欢手冲咖啡", confidence=0.75, source_id="turn_1")],
        now=t0,
        rules=rules,
    )
    assert len(s1.beliefs) == 1
    assert s1.beliefs[0].status == "candidate"
    assert s1.beliefs[0].evidence_count == 1
    assert s1.beliefs[0].expires_at == pytest.approx(t0 + rules.epistemic_hygiene.candidate_ttl_seconds)

    # Second evidence promotes to verified and clears expiry.
    s2 = reconcile_beliefs(
        s1,
        [CandidateBelief(subject="owner", claim="喜欢手冲咖啡", confidence=0.82, source_id="turn_2")],
        now=t0 + 60,
        rules=rules,
    )
    assert len(s2.beliefs) == 1
    assert s2.beliefs[0].status == "verified"
    assert s2.beliefs[0].evidence_count == 2
    assert s2.beliefs[0].expires_at is None
    assert s2.beliefs[0].source_ids == ["turn_1", "turn_2"]

    # Explicit high-confidence (>=0.9) promotes immediately; uncorroborated candidate expires after TTL.
    s3 = reconcile_beliefs(
        s2,
        [
            CandidateBelief(subject="owner", claim="最近在学剪辑", confidence=0.65, source_id="turn_3"),
            CandidateBelief(
                subject="owner",
                claim="忌口香菜",
                confidence=0.95,
                explicit_user_stated=True,
                source_id="turn_3",
            ),
        ],
        now=t0 + 120,
        rules=rules,
    )
    assert len(s3.beliefs) == 3

    # Advance beyond TTL: unverified candidate is pruned, verified beliefs remain.
    expired_time = t0 + 120 + rules.epistemic_hygiene.candidate_ttl_seconds + 10
    s4 = reconcile_beliefs(s3, [], now=expired_time, rules=rules)
    claims = {b.claim: b.status for b in s4.beliefs}
    assert claims == {"喜欢手冲咖啡": "verified", "忌口香菜": "verified"}


def test_migrate_legacy_affinity_all_tiers() -> None:
    expected = [
        (-80, "HOSTILE"),
        (-30, "WARY"),
        (0, "STRANGER"),
        (45, "ACQUAINTANCE"),
        (72, "FAMILIAR"),
        (95, "CLOSE"),
    ]
    for raw, tier in expected:
        migrated = migrate_legacy_affinity(raw, actor_key=f"u_{raw}", now=1234.0)
        assert migrated.schema_version == 2
        assert migrated.tier == tier
        assert -1.0 <= migrated.axes.trust <= 1.0
        assert 0.0 <= migrated.axes.familiarity <= 1.0
        assert 0.0 <= migrated.axes.friction <= 1.0


def test_affect_ring_buffer_decay_thresholds_lru_and_thread_safety() -> None:
    rules = load_fsm_rules()
    buf = AffectRingBuffer(rules=rules, max_keys=3)
    t0 = 5000.0

    # Fatigue event triggers user_fatigue override projection with zero floats.
    fatigue = SemanticEvent(event_type="USER_EXPRESSED_FATIGUE", confidence=0.9)
    buf.ingest_event("session_a", fatigue, now=t0)
    proj = buf.project_directive("session_a", now=t0 + 5)
    assert proj.override_skill == "user_fatigue"
    assert proj.tone_hint and not _FLOAT_RE.search(proj.tone_hint)
    assert proj.avatar_emotion == "shy"

    # After override TTL expires, override clears and affect decays exponentially.
    after_ttl = t0 + rules.affect_decay.override_ttl_seconds + 1
    proj_after = buf.project_directive("session_a", now=after_ttl)
    assert proj_after.override_skill is None

    # Test half-life decay on annoyance (900s half-life).
    buf.record_signal("session_b", annoyance_delta=0.8, now=t0)
    snap_half = buf.get_snapshot("session_b", now=t0 + rules.affect_decay.half_life_seconds.annoyance)
    assert snap_half.annoyance == pytest.approx(0.4, abs=1e-4)

    # Threshold projection without raw floats on high annoyance.
    buf.record_signal("session_c", annoyance_delta=0.7, now=t0)
    troll_proj = buf.project_directive("session_c", now=t0)
    assert troll_proj.override_skill == "troll_defense"
    assert troll_proj.avatar_emotion == "angry"
    assert not _FLOAT_RE.search(troll_proj.tone_hint)

    # LRU eviction keeps buffer bounded at max_keys=3.
    buf.record_signal("session_d", valence_delta=0.4, now=t0 + 10)
    assert len(buf) == 3

    # Concurrent updates stay consistent and bounded.
    def _worker(idx: int) -> None:
        key = f"k_{idx % 5}"
        buf.record_signal(key, valence_delta=0.1, arousal_delta=0.1, now=t0 + idx)
        buf.project_directive(key, now=t0 + idx + 1)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_worker, range(40)))
    assert len(buf) <= 3
