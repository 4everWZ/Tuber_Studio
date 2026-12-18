"""Pure deterministic FSM reducer for relationship tiers, axes, cooldowns, and epistemic hygiene."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Sequence
from typing import Any

from .models import (
    TIER_ORDER,
    CandidateBelief,
    EpistemicBelief,
    FSMRules,
    RelationshipAxes,
    RelationshipEvidence,
    RelationshipState,
    RelationshipTier,
    SemanticEvent,
)

_WHITESPACE_RE = re.compile(r"\s+")


def _clamp_step(delta: float, bounds: tuple[float, float]) -> float:
    low, high = bounds
    return max(low, min(high, float(delta)))


def _clamp_unit_non_negative(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _clamp_trust(value: float) -> float:
    return max(-1.0, min(1.0, float(value)))


def _evaluate_tier_transition(
    current_tier: RelationshipTier,
    axes: RelationshipAxes,
    verified_sessions: int,
    rules: FSMRules,
) -> RelationshipTier:
    tier = current_tier
    for _ in range(len(TIER_ORDER)):
        tier_rule = rules.tiers[tier]
        if tier_rule.down is not None and axes.trust <= tier_rule.down.max_trust:
            tier = tier_rule.down.target
            continue
        if (
            tier_rule.up is not None
            and axes.trust >= tier_rule.up.min_trust
            and verified_sessions >= tier_rule.up.min_verified_sessions
        ):
            tier = tier_rule.up.target
            continue
        break
    return tier


def apply_semantic_event(
    state: RelationshipState,
    event: SemanticEvent,
    rules: FSMRules,
    now: float,
) -> RelationshipState:
    """Apply one SemanticEvent deterministically with confidence gating, cooldowns, step limits, and hysteresis."""
    rule = rules.events.get(event.event_type)
    if rule is None or event.confidence < rule.min_confidence:
        return state.model_copy(deep=True)

    last_applied = state.cooldowns.get(event.event_type)
    if last_applied is not None and (now - last_applied) < rule.cooldown_seconds:
        return state.model_copy(deep=True)

    trust_delta = _clamp_step(rule.axes_delta.trust, rules.step_limits.trust)
    fam_delta = _clamp_step(rule.axes_delta.familiarity, rules.step_limits.familiarity)
    fric_delta = _clamp_step(rule.axes_delta.friction, rules.step_limits.friction)

    new_axes = RelationshipAxes(
        trust=_clamp_trust(state.axes.trust + trust_delta),
        familiarity=_clamp_unit_non_negative(state.axes.familiarity + fam_delta),
        friction=_clamp_unit_non_negative(state.axes.friction + fric_delta),
    )
    new_tier = _evaluate_tier_transition(state.tier, new_axes, state.verified_sessions, rules)
    new_cooldowns = dict(state.cooldowns)
    new_cooldowns[event.event_type] = float(now)
    evidence = list(state.evidence)
    if event.source_id:
        receipt = event_receipt_id(event.source_id)
        if any(item.source_id == receipt and item.event_type == event.event_type for item in evidence):
            return state.model_copy(deep=True)
        evidence.append(RelationshipEvidence(
            source_id=receipt, channel=event.channel or "interaction",
            event_type=event.event_type, occurred_at=now,
        ))

    return state.model_copy(
        update={
            "tier": new_tier,
            "axes": new_axes,
            "cooldowns": new_cooldowns,
            "evidence": evidence[-24:],
            "updated_at": float(now),
        },
        deep=True,
    )


def event_receipt_id(source_id: str) -> str:
    """Opaque pointer shared by the receipt and operator audit, including for long live event IDs."""
    return hashlib.sha256(source_id.encode()).hexdigest()[:24]


def admit_verified_interaction(state: RelationshipState, rules: FSMRules, now: float) -> RelationshipState:
    """Count one session across uninterrupted, authenticated inbound interactions."""
    if state.last_verified_at is None or now - state.last_verified_at >= rules.session_idle_seconds:
        # A neutral receipt alone must never undo distrust or demote a migrated profile.
        state = state.model_copy(update={"verified_sessions": state.verified_sessions + 1})
    return state.model_copy(update={"last_verified_at": now, "updated_at": now})


def merge_relationship_states(states: list[RelationshipState], rules: FSMRules) -> RelationshipState:
    """Compute a reversible projection for linked actors without copying claims or profile fields."""
    if len(states) == 1:
        return states[0]
    axes = RelationshipAxes(
        trust=_clamp_trust(sum(state.axes.trust for state in states)),
        familiarity=_clamp_unit_non_negative(sum(state.axes.familiarity for state in states)),
        friction=_clamp_unit_non_negative(sum(state.axes.friction for state in states)),
    )
    sessions = sum(state.verified_sessions for state in states)
    evidence = sorted(
        (item for state in states for item in state.evidence), key=lambda item: item.occurred_at,
    )
    return RelationshipState(
        tier=_evaluate_tier_transition("STRANGER", axes, sessions, rules), axes=axes,
        verified_sessions=sessions, evidence=evidence[-24:],
    )


def record_verified_session(
    state: RelationshipState,
    rules: FSMRules,
    now: float,
    *,
    count: int = 1,
) -> RelationshipState:
    """Increment verified session count and re-evaluate tier promotion hysteresis."""
    if count < 0:
        raise ValueError("verified_sessions 增量不能为负数")
    new_sessions = state.verified_sessions + count
    new_tier = _evaluate_tier_transition(state.tier, state.axes, new_sessions, rules)
    return state.model_copy(
        update={
            "verified_sessions": new_sessions,
            "tier": new_tier,
            "updated_at": float(now),
        },
        deep=True,
    )


def _normalize_belief_key(subject: str, claim: str) -> str:
    norm_subject = _WHITESPACE_RE.sub(" ", subject.strip().lower())
    norm_claim = _WHITESPACE_RE.sub(" ", claim.strip().lower())
    return hashlib.sha256(f"{norm_subject}::{norm_claim}".encode()).hexdigest()[:24]


def _coerce_candidate(item: CandidateBelief | EpistemicBelief | dict[str, Any]) -> CandidateBelief:
    if isinstance(item, CandidateBelief):
        return item
    if isinstance(item, EpistemicBelief):
        return CandidateBelief(
            belief_id=item.belief_id,
            subject=item.subject,
            claim=item.claim,
            confidence=item.confidence,
            explicit_user_stated=item.status == "verified",
            source_id=item.source_ids[0] if item.source_ids else None,
        )
    return CandidateBelief.model_validate(item)


def reconcile_beliefs(
    state: RelationshipState,
    candidates: Sequence[CandidateBelief | EpistemicBelief | dict[str, Any]],
    now: float,
    rules: FSMRules,
    *,
    audience: str = "legacy",
) -> RelationshipState:
    """Prune expired candidate beliefs, deduplicate evidence, and promote only verified beliefs."""
    hygiene = rules.epistemic_hygiene
    kept: dict[str, EpistemicBelief] = {}
    key_index: dict[str, str] = {}

    for belief in state.beliefs:
        if belief.status == "candidate" and belief.expires_at is not None and belief.expires_at <= now:
            continue
        copy = belief.model_copy(deep=True)
        kept[copy.belief_id] = copy
        if copy.audience == audience:
            key_index[_normalize_belief_key(copy.subject, copy.claim)] = copy.belief_id

    for raw_candidate in candidates:
        cand = _coerce_candidate(raw_candidate)
        norm_key = _normalize_belief_key(cand.subject, cand.claim)
        existing_id = key_index.get(norm_key)
        source_list = [cand.source_id] if cand.source_id else []

        if existing_id is not None:
            existing = kept[existing_id]
            if cand.source_id and cand.source_id in existing.source_ids:
                continue
            merged_sources = list(dict.fromkeys([*existing.source_ids, *source_list]))[:32]
            new_count = existing.evidence_count + 1
            new_conf = max(existing.confidence, cand.confidence)
            should_promote = (
                existing.status == "verified"
                or new_count >= hygiene.promote_min_evidence
                or (cand.explicit_user_stated and cand.confidence >= hygiene.explicit_promote_confidence)
            )
            status = "verified" if should_promote else "candidate"
            expires_at = None if status == "verified" else float(now + hygiene.candidate_ttl_seconds)
            kept[existing_id] = existing.model_copy(
                update={
                    "status": status,
                    "confidence": new_conf,
                    "evidence_count": new_count,
                    "last_seen_at": float(now),
                    "expires_at": expires_at,
                    "source_ids": merged_sources,
                }
            )
        else:
            belief_id = cand.belief_id if cand.belief_id and cand.belief_id not in kept else f"bel_{audience}_{norm_key}"
            should_promote = (
                hygiene.promote_min_evidence <= 1
                or (cand.explicit_user_stated and cand.confidence >= hygiene.explicit_promote_confidence)
            )
            status = "verified" if should_promote else "candidate"
            expires_at = None if status == "verified" else float(now + hygiene.candidate_ttl_seconds)
            kept[belief_id] = EpistemicBelief(
                belief_id=belief_id,
                subject=cand.subject,
                claim=cand.claim,
                status=status,
                confidence=cand.confidence,
                evidence_count=1,
                first_seen_at=float(now),
                last_seen_at=float(now),
                expires_at=expires_at,
                source_ids=source_list,
                audience=audience,
            )
            key_index[norm_key] = belief_id

    return state.model_copy(
        update={"beliefs": list(kept.values()), "updated_at": float(now)},
        deep=True,
    )


def migrate_legacy_affinity(
    raw_affinity: int,
    *,
    actor_key: str = "default",
    verified_sessions: int | None = None,
    now: float | None = None,
) -> RelationshipState:
    """Convert legacy integer affinity (-100..100) into schema_version=2 RelationshipState."""
    score = max(-100, min(100, int(raw_affinity)))
    ts = float(time.time() if now is None else now)

    if score <= -50:
        tier: RelationshipTier = "HOSTILE"
        trust = max(-1.0, score / 100.0)
        sessions = 0
    elif score <= -10:
        tier = "WARY"
        trust = score / 100.0
        sessions = 0
    elif score < 30:
        tier = "STRANGER"
        trust = max(-0.09, min(0.24, score / 100.0))
        sessions = 0
    elif score < 60:
        tier = "ACQUAINTANCE"
        trust = 0.25 + (score - 30) / 100.0
        sessions = 1
    elif score < 85:
        tier = "FAMILIAR"
        trust = 0.65 + (score - 60) / 125.0
        sessions = 5
    else:
        tier = "CLOSE"
        trust = min(1.0, 0.85 + (score - 85) / 100.0)
        sessions = 10

    familiarity = max(0.0, min(1.0, (score + 10) / 110.0)) if score > -10 else 0.0
    friction = max(0.0, min(1.0, abs(score) / 100.0)) if score < 0 else 0.0
    resolved_sessions = sessions if verified_sessions is None else max(0, int(verified_sessions))

    return RelationshipState(
        schema_version=2,
        actor_key=actor_key,
        tier=tier,
        axes=RelationshipAxes(
            trust=round(trust, 4),
            familiarity=round(familiarity, 4),
            friction=round(friction, 4),
        ),
        verified_sessions=resolved_sessions,
        updated_at=ts,
    )
