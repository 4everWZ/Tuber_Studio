"""Audience self-service opt-out hook for direct inbox comment interactions."""

from __future__ import annotations

from typing import Any

from ...persona.memory.relationships import detect_memory_opt_out_command
from ..kernel.inputs import bind_response_actors


def apply_direct_comment_opt_out(
    browsing: Any,
    row: dict[str, Any],
    thread: dict[str, Any],
    source: dict[str, Any],
    *,
    canonical: str,
    character: dict[str, Any],
    config: dict[str, Any],
    social_lookup: Any,
    trusted_uids: Any,
) -> str | None:
    """Apply audience opt-out/opt-in only when the comment is a verified direct interaction with self."""
    if not config.get("audience_self_forget_enabled", True):
        return None
    opt_cmd = detect_memory_opt_out_command(source["text"])
    if opt_cmd is None:
        return None
    bound_actors = bind_response_actors(
        {"thread": thread},
        {"account_uid": str(row["account_id"] or "")},
        character=character,
        social_lookup=social_lookup,
        trusted_uids=trusted_uids,
    )
    nature = ((bound_actors.get("thread") or {}).get("addressing") or {}).get("conversation_nature")
    if nature != "direct_interaction_with_self":
        return None
    browsing.runtime.relationships.apply_audience_opt_out(
        row["account_id"],
        row["character_id"],
        "bilibili",
        str(source["author_uid"]),
        enabled=(opt_cmd == "remember"),
        source_id=canonical,
        quote=source["text"],
    )
    return opt_cmd
