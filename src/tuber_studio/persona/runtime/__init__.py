"""Persona runtime FSM, affect ring buffer, neutral observer, and 3-layer prompt compiler."""

from .affect import AffectRingBuffer
from .bootstrap import PersonaRuntime, build_persona_runtime, schedule_runtime_post_turn
from .compiler import PersonaPromptCompiler, match_active_lore
from .models import (
    TIER_ORDER,
    AffectDecayRule,
    AffectProjection,
    AffectSnapshot,
    CandidateBelief,
    EpistemicBelief,
    EpistemicHygieneRule,
    FSMRules,
    ObserverResult,
    ObserverSettings,
    RelationshipAxes,
    RelationshipState,
    RelationshipTier,
    SceneState,
    SemanticEvent,
    SemanticEventType,
    normalize_scene_mode,
)
from .observer import INTERACTIVE_CHANNEL_ALLOWLIST, OBSERVER_JSON_SCHEMA, NeutralObserverService
from .reducer import (
    apply_semantic_event,
    migrate_legacy_affinity,
    reconcile_beliefs,
    record_verified_session,
)
from .rules_loader import (
    load_fsm_rules,
    load_skill_markdown,
    resolve_scene_skill_name,
    resolve_skill_path,
)

__all__ = [
    "AffectDecayRule",
    "AffectProjection",
    "AffectRingBuffer",
    "AffectSnapshot",
    "CandidateBelief",
    "EpistemicBelief",
    "EpistemicHygieneRule",
    "FSMRules",
    "INTERACTIVE_CHANNEL_ALLOWLIST",
    "NeutralObserverService",
    "OBSERVER_JSON_SCHEMA",
    "ObserverResult",
    "ObserverSettings",
    "PersonaPromptCompiler",
    "match_active_lore",
    "PersonaRuntime",
    "RelationshipAxes",
    "RelationshipState",
    "RelationshipTier",
    "SceneState",
    "SemanticEvent",
    "SemanticEventType",
    "TIER_ORDER",
    "apply_semantic_event",
    "build_persona_runtime",
    "load_fsm_rules",
    "load_skill_markdown",
    "migrate_legacy_affinity",
    "normalize_scene_mode",
    "reconcile_beliefs",
    "record_verified_session",
    "resolve_scene_skill_name",
    "resolve_skill_path",
    "schedule_runtime_post_turn",
]
