"""Shared relationship schema types, owner scope projections, and familiarity helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, NamedTuple

from pydantic import Field, StrictBool, StringConstraints, field_validator

from ...core.models import StrictModel
from ...core.store import dump
from ..runtime.models import (
    TIER_ORDER,
    AffectProjection,
    EpistemicBelief,
    FSMRules,
    RelationshipState,
    RelationshipTier,
)
from ..runtime.rules_loader import load_fsm_rules
from .relationship_world import DEFAULT_OWNER_TIER

LIVE_SCORE_TTL = 7200
LIVE_SCORE_LIMIT = 2000
SCORE_COOLDOWN = 10
SCORE_DAILY_LIMIT = 50
FAMILIAR_AFFINITY_THRESHOLD = 60
FAMILIAR_TIERS = frozenset({"FAMILIAR", "CLOSE"})

_DEFAULT_RULES: FSMRules | None = None
_STATE_FIELDS = frozenset(RelationshipState.model_fields)


def default_fsm_rules() -> FSMRules:
    global _DEFAULT_RULES
    if _DEFAULT_RULES is None:
        _DEFAULT_RULES = load_fsm_rules()
    return _DEFAULT_RULES


def is_familiar(view_or_val: Any) -> bool:
    """Resolve an authorized tier, falling back to legacy scores or stage-only projections."""
    if isinstance(view_or_val, dict):
        raw_tier = str(view_or_val.get("tier") or "").strip().upper()
        if raw_tier:
            return raw_tier in FAMILIAR_TIERS
        if "affinity" not in view_or_val and (stage := view_or_val.get("stage")):
            return any(stage == default_fsm_rules().tiers[tier].label for tier in FAMILIAR_TIERS)
        raw = view_or_val.get("affinity", 0)
    elif isinstance(view_or_val, str):
        upper = view_or_val.strip().upper()
        if upper in TIER_ORDER:
            return upper in FAMILIAR_TIERS
        raw = view_or_val
    else:
        raw = view_or_val
    try:
        return int(raw if raw is not None else 0) >= FAMILIAR_AFFINITY_THRESHOLD
    except (TypeError, ValueError):
        return False


class OwnerRelationshipScope(NamedTuple):
    account_id: str
    character_id: str
    character_version: int
    principal: str
    platform: str
    uid: str
    memory_revision: int
    profile_revision: float | None

    @property
    def affect_key(self) -> str:
        return "owner_chat:" + dump(self)


@dataclass(frozen=True)
class OwnerRelationshipView:
    scope: OwnerRelationshipScope | None = None
    tier: RelationshipTier = DEFAULT_OWNER_TIER
    affect_projection: AffectProjection | None = None
    verified_beliefs: tuple[EpistemicBelief, ...] = ()
    cues: tuple[str, ...] = ()


ProfileEntry = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class UserProfile(StrictModel):
    personalization_enabled: StrictBool
    nickname: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]
    preferences: list[ProfileEntry] = Field(max_length=10)
    important_events: list[ProfileEntry] = Field(max_length=10)

    @field_validator("preferences", "important_events")
    @classmethod
    def unique_entries(cls, entries):
        return list(dict.fromkeys(entries))
