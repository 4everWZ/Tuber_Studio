"""Strict data contracts for the persona runtime FSM, affect ring buffer, observer, and compiler."""

from __future__ import annotations

import time
from typing import Literal

from pydantic import Field, StrictBool, field_validator

from ...core.models import Animation, Emotion, StrictModel

SceneState = Literal["chat", "game", "radio", "work"]
RelationshipTier = Literal["HOSTILE", "WARY", "STRANGER", "ACQUAINTANCE", "FAMILIAR", "CLOSE"]
SemanticEventType = Literal[
    "USER_EXPRESSED_FATIGUE",
    "TROLL_BAIT",
    "HOSTILE_ATTACK",
    "MEANINGFUL_COLLABORATION",
    "WARM_ACKNOWLEDGEMENT",
    "PLAYFUL_BANTER",
    "BOUNDARY_RESPECTED",
    "REPEATED_SPAM",
    "LIGHT_ENGAGEMENT",
    "CORRECTION_RECEIVED",
    "AGREEMENT_MADE",
    "AGREEMENT_KEPT",
]

TIER_ORDER: tuple[RelationshipTier, ...] = (
    "HOSTILE",
    "WARY",
    "STRANGER",
    "ACQUAINTANCE",
    "FAMILIAR",
    "CLOSE",
)

_SCENE_NORMALIZE_MAP: dict[str, SceneState] = {
    "chat": "chat",
    "daily": "chat",
    "casual": "chat",
    "日常": "chat",
    "闲聊": "chat",
    "game": "game",
    "gaming": "game",
    "开黑": "game",
    "radio": "radio",
    "深夜电台": "radio",
    "work": "work",
    "工作": "work",
}


def normalize_scene_mode(raw: str | None, *, default: SceneState = "chat") -> SceneState:
    """Normalize legacy or UI scene aliases into one of the four canonical SceneState modes."""
    if not isinstance(raw, str):
        return default
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    return _SCENE_NORMALIZE_MAP.get(cleaned, default)


def _clamp_unit(value: float) -> float:
    return max(-1.0, min(1.0, float(value)))


class RelationshipAxes(StrictModel):
    """Continuous relationship coordinates clamped strictly to [-1.0, 1.0]."""

    trust: float = 0.0
    familiarity: float = 0.0
    friction: float = 0.0

    @field_validator("trust", "familiarity", "friction", mode="after")
    @classmethod
    def clamp_axis(cls, value: float) -> float:
        return _clamp_unit(value)


class EpistemicBelief(StrictModel):
    """Tracked candidate or verified belief about a participant or recurring context."""

    belief_id: str = Field(min_length=1, max_length=120)
    subject: str = Field(default="speaker", min_length=1, max_length=64)
    claim: str = Field(min_length=1, max_length=240)
    status: Literal["candidate", "verified"] = "candidate"
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    evidence_count: int = Field(default=1, ge=1)
    first_seen_at: float
    last_seen_at: float
    expires_at: float | None = None
    source_ids: list[str] = Field(default_factory=list, max_length=32)
    audience: Literal["legacy", "owner", "private", "public"] = "legacy"


class RelationshipEvidence(StrictModel):
    """Provenance for the operator view. Never retain quoted messages or a raw platform target."""

    source_id: str = Field(min_length=1, max_length=32)
    event_type: SemanticEventType
    channel: str = Field(max_length=40)
    occurred_at: float


class RelationshipState(StrictModel):
    """Versioned relationship FSM state for a single speaker/actor key."""

    schema_version: int = 2
    actor_key: str = Field(default="default", min_length=1, max_length=384)
    tier: RelationshipTier = "STRANGER"
    axes: RelationshipAxes = Field(default_factory=RelationshipAxes)
    verified_sessions: int = Field(default=0, ge=0)
    cooldowns: dict[str, float] = Field(default_factory=dict)
    beliefs: list[EpistemicBelief] = Field(default_factory=list)
    evidence: list[RelationshipEvidence] = Field(default_factory=list, max_length=24)
    last_verified_at: float | None = None
    updated_at: float = Field(default_factory=time.time)


class SemanticEvent(StrictModel):
    """Discrete interaction signal emitted by the neutral post-turn observer or runtime hooks."""

    event_type: SemanticEventType
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str = Field(default="", max_length=240)
    source_id: str | None = Field(default=None, max_length=120)
    channel: str | None = Field(default=None, max_length=40)
    timestamp: float | None = None


class CandidateBelief(StrictModel):
    """Candidate belief extracted from a single turn before epistemic reconciliation."""

    belief_id: str | None = Field(default=None, max_length=120)
    subject: str = Field(default="speaker", min_length=1, max_length=64)
    claim: str = Field(min_length=1, max_length=240)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    explicit_user_stated: bool = False
    source_id: str | None = Field(default=None, max_length=120)


class ObserverResult(StrictModel):
    """Structured output returned by NeutralObserverService."""

    events: list[SemanticEvent] = Field(default_factory=list, max_length=8)
    candidate_beliefs: list[CandidateBelief] = Field(default_factory=list, max_length=8)


class AffectSnapshot(StrictModel):
    """Point-in-time ephemeral affect coordinates held in the thread-safe ring buffer."""

    valence: float = 0.0
    arousal: float = 0.0
    annoyance: float = 0.0
    active_override: str | None = None
    override_expires_at: float | None = None
    updated_at: float = Field(default_factory=time.time)

    @field_validator("valence", mode="after")
    @classmethod
    def clamp_valence(cls, value: float) -> float:
        return _clamp_unit(value)

    @field_validator("arousal", mode="after")
    @classmethod
    def clamp_arousal(cls, value: float) -> float:
        return _clamp_unit(value)

    @field_validator("annoyance", mode="after")
    @classmethod
    def clamp_annoyance(cls, value: float) -> float:
        return max(0.0, min(1.0, float(value)))


class AffectProjection(StrictModel):
    """Discrete threshold-only directive and avatar tag projection (no raw floats)."""

    tone_hint: str = ""
    override_skill: str | None = None
    avatar_emotion: Emotion = "idle"
    avatar_animation: Animation = "talk"


class ObserverSettings(StrictModel):
    """Control-plane settings for the neutral post-turn observer."""

    enabled: StrictBool = True


class TierUpTransition(StrictModel):
    target: RelationshipTier
    min_trust: float = Field(ge=-1.0, le=1.0)
    min_verified_sessions: int = Field(default=0, ge=0)


class TierDownTransition(StrictModel):
    target: RelationshipTier
    max_trust: float = Field(ge=-1.0, le=1.0)


class TierRule(StrictModel):
    label: str = Field(min_length=1, max_length=24)
    strategy_hint: str = Field(min_length=1, max_length=240)
    up: TierUpTransition | None = None
    down: TierDownTransition | None = None


class EventAxesDelta(StrictModel):
    trust: float = 0.0
    familiarity: float = 0.0
    friction: float = 0.0


class AffectSignal(StrictModel):
    valence: float = 0.0
    arousal: float = 0.0
    annoyance: float = 0.0


class EventRule(StrictModel):
    axes_delta: EventAxesDelta
    min_confidence: float = Field(ge=0.75, le=1.0)
    cooldown_seconds: float = Field(ge=0.0)
    affect_signal: AffectSignal | None = None
    override_trigger: str | None = None


class AffectHalfLife(StrictModel):
    valence: float = Field(gt=0.0)
    arousal: float = Field(gt=0.0)
    annoyance: float = Field(gt=0.0)


class ProjectionThresholds(StrictModel):
    annoyance_high: float = Field(default=0.55, ge=0.0, le=1.0)
    annoyance_mild: float = Field(default=0.25, ge=0.0, le=1.0)
    valence_high: float = Field(default=0.35, ge=-1.0, le=1.0)
    valence_warm: float = Field(default=0.18, ge=-1.0, le=1.0)
    valence_low: float = Field(default=-0.25, ge=-1.0, le=1.0)
    arousal_high: float = Field(default=0.25, ge=-1.0, le=1.0)


class AffectDecayRule(StrictModel):
    half_life_seconds: AffectHalfLife
    override_ttl_seconds: float = Field(default=600.0, gt=0.0)
    projection_thresholds: ProjectionThresholds = Field(default_factory=ProjectionThresholds)


class EpistemicHygieneRule(StrictModel):
    candidate_ttl_seconds: float = Field(default=604800.0, gt=0.0)
    promote_min_evidence: int = Field(default=2, ge=1)
    explicit_promote_confidence: float = Field(default=0.9, ge=0.5, le=1.0)


class StepLimits(StrictModel):
    trust: tuple[float, float]
    familiarity: tuple[float, float]
    friction: tuple[float, float]


class FSMRules(StrictModel):
    """Validated schema for config/persona_runtime/fsm_rules.json."""

    schema_version: int = 2
    scene_aliases: dict[str, SceneState]
    public_channel_scenes: dict[str, str]
    tiers: dict[RelationshipTier, TierRule]
    step_limits: StepLimits
    events: dict[SemanticEventType, EventRule]
    affect_decay: AffectDecayRule
    epistemic_hygiene: EpistemicHygieneRule
    session_idle_seconds: float = Field(default=1800.0, gt=0.0)
