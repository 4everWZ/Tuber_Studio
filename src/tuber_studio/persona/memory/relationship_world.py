"""Operator diagnostics and the much narrower, text-only interpersonal projection."""

from __future__ import annotations

from ..runtime.models import FSMRules, RelationshipState

DEFAULT_OWNER_TIER = "FAMILIAR"

# Only these observations may carry a private claim into the corresponding private context.
_AUDIENCES = {
    "owner_chat": "owner", "operator_chat": "owner", "private_call": "owner",
    "direct_message": "private", "comment_reply": "public", "live": "public",
}
_RECENT_CUES = {
    "CORRECTION_RECEIVED": "对方最近纠正过你的一个误解。",
    "AGREEMENT_MADE": "你们最近有过约定，履行情况还没确认。",
    "AGREEMENT_KEPT": "对方最近确认过一次约定已经兑现。",
    "MEANINGFUL_COLLABORATION": "你们最近一起解决过问题。",
    "WARM_ACKNOWLEDGEMENT": "对方最近的肯定让你有点开心。",
    "PLAYFUL_BANTER": "最近你们开过玩笑，气氛轻松。",
    "BOUNDARY_RESPECTED": "对方最近尊重了你的界限，你放松了一点。",
}


def audience_for(channel: str) -> str:
    return _AUDIENCES.get(channel, "legacy")


def interaction_audience(channel: str) -> str:
    """External interactions never inherit the operator's private or unclassified history."""
    return "private" if audience_for(channel) == "private" else "public"


def project_relationship(
    state: RelationshipState, rules: FSMRules, *, owner: bool, now: float, audience: str, local: RelationshipState,
    linked_owner: bool,
) -> dict:
    """Separate the owner's identity from interpersonal trust. No identity creates privileges here."""
    tier = state.tier
    if (owner or linked_owner) and tier in {"STRANGER", "ACQUAINTANCE"}:
        tier = DEFAULT_OWNER_TIER
    stage = rules.tiers[tier].label
    cues = [f"对方是号主，你们的相处状态是{stage}。" if owner else f"你们目前的关系是{stage}。"]
    if state.axes.friction >= rules.affect_decay.projection_thresholds.annoyance_mild:
        cues.append("你们有些摩擦，还有点别扭。")
    elif state.axes.trust < 0:
        cues.append("你对这个人还有些保留。")
    elif state.axes.familiarity >= 0.25:
        cues.append("你对这个人的说话方式已经有些熟悉。")
    recent = next((
        item for item in reversed(state.evidence)
        if 0 <= now - item.occurred_at < rules.epistemic_hygiene.candidate_ttl_seconds
        and (audience_for(item.channel) == "public"
             or (audience_for(item.channel) == audience and item in local.evidence))
        and item.event_type in _RECENT_CUES
    ), None)
    if recent is not None:
        cues.append(_RECENT_CUES[recent.event_type])
    return {
        "enabled": True, "owner": owner, "tier": tier, "stage": stage, "cues": cues,
        "axes": state.axes.model_dump(), "verified_sessions": state.verified_sessions,
        "sources": [e.model_dump() for e in reversed(state.evidence)],
    }


def interaction_view(runtime, character, account_id, platform, uid, *, channel: str) -> dict:
    """Build one scope-checked prompt across native and legacy interaction transports."""
    projection = getattr(getattr(runtime, "world_state", None), "social_context", None)
    if callable(projection):
        return projection(character, account_id, platform, uid, channel=channel)
    memory = getattr(runtime, "daily_memory", None)
    return runtime.relationships.prompt_directive_view(
        character["id"], platform, uid, account_id=account_id,
        character=character, private_owner=getattr(memory, "private_owner", None),
        channel=channel,
    )
